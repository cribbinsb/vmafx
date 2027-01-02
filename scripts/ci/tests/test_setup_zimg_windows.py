# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Every Windows job installs zimg through one script, with its C runtime's triplet, and the
script bounds each vcpkg install attempt and tries a stopped or failed one again."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import signal
import sys
import time
from collections.abc import Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest

from scripts.lib.safe_subprocess import CommandTimedOut
from scripts.lib.safe_subprocess import run as run_command

REPO = Path(__file__).resolve().parents[3]
WORKFLOWS = REPO / ".github" / "workflows"
SCRIPT = REPO / "scripts" / "ci" / "setup-zimg-windows.ps1"
GIT = shutil.which("git") or "/usr/bin/git"
TRIPLET = "x64-windows-static-md"
CALL = re.compile(r"setup-zimg-windows\.ps1 -Triplet (\S+)")
ACTION_TRIPLET = re.compile(
    r"uses:\s+\./\.github/actions/zimg-windows\n(?:\s+[^\n]+\n)*?\s+with:\n\s+triplet:\s+(\S+)"
)
DIRECT_INSTALL = re.compile(r"vcpkg install [\"']?zimg:")
EXPECTED_CALLS = {
    "build.yml": ["x64-windows-static-md"],
    "ffmpeg-integration.yml": ["x64-windows-static-md"],
    "libvmaf-build-matrix.yml": ["x64-windows-static-md", "arm64-windows-static-md"],
    "windows-tester-bundle.yml": ["$env:ZIMG_TRIPLET"],
}


def workflow_triplets(text: str) -> list[str]:
    """Return every Windows zimg triplet configured via the action or direct script call."""
    return [*ACTION_TRIPLET.findall(text), *CALL.findall(text)]


def direct_installs(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if DIRECT_INSTALL.search(line)]


def test_no_workflow_installs_zimg_on_its_own() -> None:
    found = {
        path.name: direct_installs(path.read_text(encoding="utf-8"))
        for path in sorted(WORKFLOWS.glob("*.yml"))
    }
    assert {name: lines for name, lines in found.items() if lines} == {}


def test_a_direct_install_is_refused() -> None:
    assert direct_installs('  vcpkg install "zimg:$triplet"\n') != []
    assert direct_installs("  vcpkg install zimg:x64-windows-static\n") != []


def test_a_script_call_is_not_a_direct_install() -> None:
    assert direct_installs("  run: pwsh -File scripts/ci/setup-zimg-windows.ps1 -Triplet x\n") == []


def test_each_windows_workflow_names_its_runtime_triplet() -> None:
    """Verify every Windows workflow configures its expected C-runtime triplet."""
    found = {
        workflow: workflow_triplets((WORKFLOWS / workflow).read_text(encoding="utf-8"))
        for workflow in EXPECTED_CALLS
    }
    assert found == EXPECTED_CALLS


def test_the_script_removes_libstdcxx_and_reads_it_back() -> None:
    script = (REPO / "scripts" / "ci" / "setup-zimg-windows.ps1").read_text(encoding="utf-8")
    assert "-replace '-lstdc\\+\\+', ''" in script
    assert "--static --libs zimg" in script
    assert "-match 'stdc\\+\\+'" in script


def test_the_tester_zip_triplet_follows_the_zip_runtime() -> None:
    text = (WORKFLOWS / "windows-tester-bundle.yml").read_text(encoding="utf-8")
    assert (
        "ZIMG_TRIPLET: ${{ matrix.gpu == 'sycl' && 'x64-windows-static-md'"
        " || format('{0}-windows-static', matrix.arch) }}" in text
    )
    options = (REPO / "scripts" / "ci" / "build-windows-tester-bundle.py").read_text(
        encoding="utf-8"
    )
    assert '"-Db_vscrt=mt"' in options
    assert 'SYCL_OPTIONS = ("-Denable_sycl=true", "-Db_vscrt=md"' in options


# A stand-in for vcpkg. A call with other arguments than `install zimg:<triplet>
# pkgconf:<triplet>` exits 8, and a call that meets a process of an earlier call still running
# exits 10, so a retry next to the attempt before it fails. Call n reads its mode from line n of
# $STUB_DIR/modes: `hang` starts a child process that outlives a kill of the stand-in alone and
# waits for it, `hang3` starts three, and `orphan` keeps waiting after its helper leaves a child
# behind at 10 s. `outage` answers 503 until $STUB_DIR/outage seconds after the first call and
# installs afterwards. `fail` exits 7, `failchild` starts a child and exits 7 after 10 s, and `ok`
# installs a pkgconf stand-in and a zimg.pc that names libstdc++. $STUB_DIR/child<n> lists the
# processes that call n started and that must not outlive the attempt.
VCPKG_STAND_IN = r"""#!/usr/bin/env bash
n=$(($(cat "$STUB_DIR/calls" 2>/dev/null || echo 0) + 1))
# Rename, so a kill between truncate and write never leaves an empty count.
echo "$n" >"$STUB_DIR/calls.new"
mv "$STUB_DIR/calls.new" "$STUB_DIR/calls"
if [ "${VCPKG_BINARY_SOURCES+set}" = set ]; then
    printf '%s' "$VCPKG_BINARY_SOURCES" >"$STUB_DIR/binary_sources.$n"
fi
if [ "${X_VCPKG_ASSET_SOURCES+set}" = set ]; then
    printf '%s' "$X_VCPKG_ASSET_SOURCES" >"$STUB_DIR/asset_sources.$n"
fi
if [ "$#" -ne 3 ] || [ "$1" != install ] || [ "$2" != "zimg:$STUB_TRIPLET" ] ||
    [ "$3" != "pkgconf:$STUB_TRIPLET" ]; then
    echo "vcpkg stand-in call $n: unexpected arguments: $*"
    exit 8
fi
for pid in $(cat "$STUB_DIR"/child* 2>/dev/null); do
    case "$(ps -o stat= -p "$pid")" in
    "" | Z*) ;;
    *)
        echo "vcpkg stand-in call $n: process $pid of an earlier call still runs"
        exit 10
        ;;
    esac
done
mode=$(sed -n "${n}p" "$STUB_DIR/modes")
echo "vcpkg stand-in call $n: $mode"
if [ "$mode" = outage ]; then
    now=$(date +%s)
    [ -f "$STUB_DIR/first" ] || echo "$now" >"$STUB_DIR/first"
    if [ $((now - $(cat "$STUB_DIR/first"))) -lt "$(cat "$STUB_DIR/outage")" ]; then
        echo "error: https://raw.githubusercontent.com/mesonbuild/meson/COPYING: failed: status code 503"
        exit 1
    fi
    mode=ok
fi
case "$mode" in
hang)
    sleep 300 </dev/null >/dev/null 2>&1 &
    echo "$!" >"$STUB_DIR/child$n"
    wait
    ;;
hang3)
    echo "$$" >"$STUB_DIR/root$n"
    for _ in 1 2 3; do
        sleep 300 </dev/null >/dev/null 2>&1 &
        echo "$!" >>"$STUB_DIR/child$n"
    done
    wait
    ;;
orphan)
    (
        sleep 300 </dev/null >/dev/null 2>&1 &
        echo "$!" >>"$STUB_DIR/child$n"
        sleep 10
    ) </dev/null >/dev/null 2>&1 &
    sleep 300 </dev/null >/dev/null 2>&1 &
    echo "$!" >>"$STUB_DIR/child$n"
    wait
    ;;
fail)
    if [ -f "$STUB_DIR/hold-fail" ]; then
        for ((i=0; i<250; i++)); do
            [ -f "$STUB_DIR/release-fail" ] && break
            sleep .02
        done
        [ -f "$STUB_DIR/release-fail" ] || exit 11
    fi
    exit 7
    ;;
failchild)
    sleep 300 </dev/null >/dev/null 2>&1 &
    echo "$!" >"$STUB_DIR/child$n"
    sleep 10
    exit 7
    ;;
rootonly)
    echo "$$" >"$STUB_DIR/root$n"
    exec sleep 300
    ;;
late|late-exit)
    echo "$$" >"$STUB_DIR/root$n"
    for ((i=0; i<400; i++)); do
        if [ -f "$STUB_DIR/spawn-late" ]; then
            sleep 30 </dev/null >/dev/null 2>&1 &
            if [ "$mode" = late-exit ]; then
                echo "$!" >"$STUB_DIR/child$n"
                exit 7
            fi
            echo "$!" >"$STUB_DIR/rootlate"
            touch "$STUB_DIR/late-ready"
            wait
            exit 0
        fi
        sleep .02
    done
    exit 11
    ;;
ok|badversion|okchild)
    if [ "$mode" = okchild ]; then
        sleep 300 </dev/null >/dev/null 2>&1 &
        echo "$!" >"$STUB_DIR/child$n"
        sleep 10
    fi
    prefix="$VCPKG_INSTALLATION_ROOT/installed/$STUB_TRIPLET"
    mkdir -p "$prefix/tools/pkgconf" "$prefix/lib/pkgconfig"
    printf 'Libs.private: -lstdc++\n' >"$prefix/lib/pkgconfig/zimg.pc"
    if [ "$mode" = badversion ]; then touch "$STUB_DIR/badversion"; fi
    cat >"$prefix/tools/pkgconf/pkgconf.exe" <<'PKGCONF'
#!/usr/bin/env bash
case "$1" in
    --static) echo -lzimg ;;
    --modversion) echo 3.0.6; [ ! -f "$STUB_DIR/badversion" ] || exit 13 ;;
esac
PKGCONF
    chmod +x "$prefix/tools/pkgconf/pkgconf.exe"
    ;;
*)
    exit 9
    ;;
esac
"""


@dataclass(frozen=True)
class ScriptRun:
    returncode: int
    output: str
    calls: int
    children: tuple[int, ...]
    exports: tuple[str, ...]
    roots: tuple[int, ...]
    binary_sources: tuple[str | None, ...] = ()
    asset_sources: tuple[str | None, ...] = ()

    @property
    def diagnostic(self) -> str:
        """Join wrapped lines of PowerShell's error display."""
        return re.sub(r"\n[ \t]+\|[ \t]+", " ", self.output)


def pwsh_or_skip() -> str:
    """Run the /proc-based stand-in on Linux and require pwsh in its CI."""
    if sys.platform != "linux":
        pytest.skip("the vcpkg stand-in needs Linux /proc/<pid>/stat")
    pwsh = shutil.which("pwsh")
    if pwsh is None:
        reason = "the Linux vcpkg stand-in needs pwsh"
        if os.environ.get("GITHUB_ACTIONS") == "true":
            pytest.fail(reason)
        pytest.skip(reason)
    assert pwsh is not None
    return pwsh


def test_stand_in_skips_without_linux_proc(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise platform selection even when Actions provides pwsh."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr(shutil, "which", lambda _: "pwsh")
    for platform in ("darwin", "win32"):
        monkeypatch.setattr(sys, "platform", platform)
        with pytest.raises(pytest.skip.Exception, match=r"Linux /proc/<pid>/stat"):
            pwsh_or_skip()


def test_linux_stand_in_requires_pwsh_in_actions(monkeypatch: pytest.MonkeyPatch) -> None:
    """Linux runs with pwsh and fails only on Actions when pwsh is absent."""
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr(shutil, "which", lambda _: "pwsh")
    assert pwsh_or_skip() == "pwsh"
    monkeypatch.setattr(shutil, "which", lambda _: None)
    with pytest.raises(pytest.fail.Exception, match="the Linux vcpkg stand-in needs pwsh"):
        pwsh_or_skip()
    monkeypatch.delenv("GITHUB_ACTIONS")
    with pytest.raises(pytest.skip.Exception, match="the Linux vcpkg stand-in needs pwsh"):
        pwsh_or_skip()


def running(pid: int) -> bool:
    """True while the process runs; a zombie that waits for its reaper counts as stopped."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    if not Path("/proc/self/stat").exists():
        return True
    try:
        stat = (Path("/proc") / str(pid) / "stat").read_text(encoding="utf-8")
    except FileNotFoundError:
        return False
    return stat.rsplit(")", 1)[1].split()[0] != "Z"


def still_running_after_stop(pids: tuple[int, ...]) -> tuple[int, ...]:
    """Allow a just-signalled process to exit even after the step's budget is spent."""
    deadline = time.monotonic() + 5
    while pids and time.monotonic() < deadline:
        pids = tuple(pid for pid in pids if running(pid))
        if pids:
            time.sleep(0.02)
    return tuple(pid for pid in pids if running(pid))


def stop_children(run: ScriptRun) -> None:
    """Remove recorded stand-in processes left running by a plant."""
    for pid in (*run.roots, *run.children):
        if running(pid):
            os.kill(pid, signal.SIGKILL)


def recorded_children(stub_dir: Path) -> tuple[int, ...]:
    """Read the child PIDs the stand-in recorded, also when the run raised."""
    return tuple(
        int(pid)
        for path in sorted(stub_dir.glob("child*"))
        for pid in path.read_text(encoding="utf-8").split()
    )


def recorded_env_values(stub_dir: Path, prefix: str, call_count: int) -> tuple[str | None, ...]:
    """Read per-call environment values recorded by the vcpkg stand-in, or None when unset."""
    values: list[str | None] = []
    for index in range(1, call_count + 1):
        marker = stub_dir / f"{prefix}.{index}"
        values.append(marker.read_text(encoding="utf-8") if marker.exists() else None)
    return tuple(values)


def _prepare_stub_env(
    tmp_path: Path,
    modes: tuple[str, ...],
    outage_seconds: int,
    triplet: str,
    vcpkg_root: Path | None,
) -> tuple[Path, Path, dict[str, str]]:
    """Materialize the vcpkg stand-in directory and isolated runner environment."""
    bin_dir = tmp_path / "bin"
    stub_dir = tmp_path / "stub"
    bin_dir.mkdir()
    stub_dir.mkdir()
    vcpkg = bin_dir / "vcpkg"
    vcpkg.write_text(VCPKG_STAND_IN, encoding="utf-8")
    vcpkg.chmod(0o755)
    (stub_dir / "outage").write_text(f"{outage_seconds}\n", encoding="utf-8")
    (stub_dir / "modes").write_text("".join(f"{mode}\n" for mode in modes), encoding="utf-8")
    env_file = tmp_path / "github-env"
    env_file.write_text("", encoding="utf-8")
    resolved_vcpkg_root = tmp_path / "vcpkg" if vcpkg_root is None else vcpkg_root
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "HOME": str(tmp_path),
        "STUB_DIR": str(stub_dir),
        "STUB_TRIPLET": triplet,
        "VCPKG_INSTALLATION_ROOT": str(resolved_vcpkg_root),
        "GITHUB_ENV": str(env_file),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "POWERSHELL_TELEMETRY_OPTOUT": "1",
        "POWERSHELL_UPDATECHECK": "Off",
        "NO_COLOR": "1",
    }
    return stub_dir, env_file, env


def run_script(
    tmp_path: Path,
    modes: tuple[str, ...],
    *args: str,
    script: Path = SCRIPT,
    timeout_seconds: float = 60.0,
    retry_pause: int | None = 0,
    outage_seconds: int = 0,
    triplet: str = TRIPLET,
    vcpkg_root: Path | None = None,
) -> ScriptRun:
    """Run one script against a fresh vcpkg fixture within an outer deadline.

    Retries follow without a pause unless `retry_pause` says otherwise.
    """
    pwsh = pwsh_or_skip()
    stub_dir, env_file, env = _prepare_stub_env(
        tmp_path, modes, outage_seconds, triplet, vcpkg_root
    )
    argv = [pwsh, "-NoProfile", "-NonInteractive", "-File", str(script), "-Triplet", triplet]
    if retry_pause is not None:
        argv += ["-RetryPauseSeconds", str(retry_pause)]
    result = run_command(
        [*argv, *args],
        allowed_executables=[pwsh],
        env=env,
        capture_output=True,
        stderr_to_stdout=True,
        text=True,
        timeout_seconds=timeout_seconds,
    )
    calls = stub_dir / "calls"
    call_count = int(calls.read_text(encoding="utf-8")) if calls.exists() else 0
    return ScriptRun(
        returncode=result.returncode,
        output=str(result.stdout),
        calls=call_count,
        children=recorded_children(stub_dir),
        exports=tuple(env_file.read_text(encoding="utf-8").splitlines()),
        roots=tuple(
            int(path.read_text(encoding="utf-8")) for path in sorted(stub_dir.glob("root*"))
        ),
        binary_sources=recorded_env_values(stub_dir, "binary_sources", call_count),
        asset_sources=recorded_env_values(stub_dir, "asset_sources", call_count),
    )


def mutant(
    tmp_path: Path, old: str, new: str, *more: tuple[str, str], source: Path = SCRIPT
) -> Path:
    """Apply uniquely anchored plants to a temporary copy of the script."""
    text = source.read_text(encoding="utf-8")
    for before, after in ((old, new), *more):
        count = text.count(before)
        if count == 0:
            pytest.fail(f"mutation anchor missing: {before!r}")
        if count != 1:
            pytest.fail(f"mutation anchor not unique ({count} matches): {before!r}")
        text = text.replace(before, after)
    path = tmp_path / "mutant.ps1"
    path.write_text(text, encoding="utf-8")
    return path


def test_mutant_reports_invalid_anchors(tmp_path: Path) -> None:
    source = tmp_path / "source.ps1"
    source.write_text("xx", encoding="utf-8")
    for anchor, diagnostic in (("missing", "anchor missing"), ("x", "anchor not unique")):
        with pytest.raises(pytest.fail.Exception, match=diagnostic):
            mutant(tmp_path, anchor, "", source=source)


def test_a_hung_attempt_is_stopped_with_its_children_and_tried_again(
    tmp_path: Path,
) -> None:
    run = run_script(tmp_path, ("hang", "ok"), "-AttemptSeconds", "2")
    try:
        assert (run.returncode, run.calls, len(run.children)) == (0, 2, 1), run.output
        assert "attempt 1 of 4" in run.output
        assert "ran past 2 s; stopped it and its child processes" in run.output
        # The stand-in's second call found the child of the first one gone.
        assert not running(run.children[0])
        assert [line.split("=", 1)[0] for line in run.exports] == [
            "PKG_CONFIG",
            "PKG_CONFIG_PATH",
        ]
    finally:
        stop_children(run)


def child_left_behind(work: Path, script: Path = SCRIPT) -> ScriptRun:
    # Two attempts, as in every plant whose second call fails: the count is part of the proof.
    # Keep the helper alive for several polls, then let it exit at 10 s before the 16 s limit.
    # After reparenting, only an earlier poll can have recorded the child.
    limits = ("-AttemptSeconds", "16", "-Attempts", "2")
    return run_script(work, ("orphan", "ok"), *limits, script=script)


def test_a_child_left_behind_by_its_exited_parent_is_stopped(tmp_path: Path) -> None:
    run = child_left_behind(tmp_path)
    try:
        assert (run.returncode, run.calls, len(run.children)) == (0, 2, 2), run.output
        assert "still runs" not in run.output
        assert not any(running(pid) for pid in run.children)
    finally:
        stop_children(run)


def test_orphan_fixture_without_direct_child_record_has_one_child_pid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    direct_record = '    echo "$!" >>"$STUB_DIR/child$n"\n    wait\n    ;;\nfail)'
    assert VCPKG_STAND_IN.count(direct_record) == 1
    # Leave the direct child out of the retry's list, but keep its PID for teardown.
    teardown_only = direct_record.replace("child$n", "root$n")
    monkeypatch.setitem(
        globals(), "VCPKG_STAND_IN", VCPKG_STAND_IN.replace(direct_record, teardown_only)
    )
    run = child_left_behind(tmp_path)
    try:
        assert (run.returncode, run.calls, len(run.children), len(run.roots)) == (
            0,
            2,
            1,
            1,
        ), run.output
        assert not any(running(pid) for pid in (*run.roots, *run.children))
    finally:
        stop_children(run)


def test_a_read_of_the_processes_only_at_the_stop_misses_a_child_left_behind(
    tmp_path: Path,
) -> None:
    script = mutant(tmp_path, POLL_SCAN, "")
    work = tmp_path / "work"
    work.mkdir()
    run = child_left_behind(work, script)
    try:
        assert (run.calls, len(run.children), run.exports) == (2, 2, ()), run.output
        assert run.returncode != 0
        survivors = [pid for pid in run.children if running(pid)]
        assert len(survivors) == 1, run.output
        assert (
            f"vcpkg stand-in call 2: process {survivors[0]} of an earlier call still runs"
            in run.output
        )
    finally:
        stop_children(run)


def test_a_retry_next_to_a_live_child_of_the_attempt_before_fails(
    tmp_path: Path,
) -> None:
    script = mutant(
        tmp_path,
        ATTEMPT_STOP,
        "$process.Kill(); $null = $process.WaitForExit(5000)",
    )
    work = tmp_path / "work"
    work.mkdir()
    limits = ("-AttemptSeconds", "2", "-Attempts", "2")
    run = run_script(work, ("hang", "ok"), *limits, script=script)
    try:
        assert (run.calls, len(run.children), run.exports) == (2, 1, ()), run.output
        assert run.returncode != 0
        assert (
            f"vcpkg stand-in call 2: process {run.children[0]} of an earlier call still runs"
            in run.output
        )
    finally:
        stop_children(run)


# vcpkg finishes between the timed wait and the stop: the plant makes the wait report a time-out
# for an install that has exited, so the stop meets a process that is gone.
ATTEMPT_WAIT = (
    "Wait-Attempt -Root $root -Seen $seen -Unidentified $unidentified "
    "-Milliseconds ($AttemptSeconds * 1000)"
)
ATTEMPT_STOP = (
    "Stop-ProcessTree -Root $root -Seen $seen -Unidentified $unidentified "
    "-Seconds $StopSeconds -CleanExit:$cleanExit"
)
POLL_SCAN = """        try {
            Add-ProcessTree -Root $Root -Seen $Seen -Unidentified $Unidentified
        }
        catch {
            throw "poll process table read failed: $($_.Exception.Message)"
        }"""
RACED_WAIT = (ATTEMPT_WAIT, f"({ATTEMPT_WAIT}) -and $false")
ZERO_EXIT_RACE = "$raced = $exitCode -eq 0"


def test_an_install_that_finishes_before_the_stop_counts(tmp_path: Path) -> None:
    script = mutant(tmp_path, *RACED_WAIT)
    work = tmp_path / "work"
    work.mkdir()
    run = run_script(work, ("ok", "ok"), script=script)
    assert (run.returncode, run.calls) == (0, 1), run.output
    assert "ran past" not in run.output
    assert [line.split("=", 1)[0] for line in run.exports] == [
        "PKG_CONFIG",
        "PKG_CONFIG_PATH",
    ]


def test_a_stop_that_ignores_the_exit_code_tries_a_finished_install_again(
    tmp_path: Path,
) -> None:
    script = mutant(tmp_path, *RACED_WAIT, (ZERO_EXIT_RACE, "$raced = $false"))
    work = tmp_path / "work"
    work.mkdir()
    run = run_script(work, ("ok", "ok"), script=script)
    assert (run.calls, run.exports) == (2, ()), run.output
    assert run.returncode != 0
    assert "Last attempt ran past 900 s" in run.diagnostic


# Every process-table read Wait-Attempt makes fails. A 1 s attempt is one poll pass whose wait
# spends the whole budget, so a read after that wait would fail an attempt whose stop succeeds
# and cost it the retry.
FAILING_POLL = (
    POLL_SCAN,
    POLL_SCAN.replace(
        "Add-ProcessTree -Root $Root -Seen $Seen -Unidentified $Unidentified",
        'throw "planted process table read failure"',
    ),
)


def test_a_poll_after_the_attempt_expired_does_not_cost_the_retry(tmp_path: Path) -> None:
    script = mutant(tmp_path, *FAILING_POLL)
    work = tmp_path / "work"
    work.mkdir()
    run = run_script(work, ("hang", "ok"), "-AttemptSeconds", "1", script=script)
    try:
        assert (run.returncode, run.calls, len(run.children)) == (0, 2, 1), run.output
        assert "vcpkg stand-in call 2: ok" in run.output
        assert "planted process table read failure" not in run.output
        assert not running(run.children[0])
    finally:
        stop_children(run)


def test_a_hung_first_attempt_is_tried_again_without_a_pause(tmp_path: Path) -> None:
    run = run_script(tmp_path, ("hang", "ok"), "-AttemptSeconds", "2", retry_pause=5)
    try:
        assert (run.returncode, run.calls, len(run.children)) == (0, 2, 1), run.output
        assert "Waiting " not in run.output
    finally:
        stop_children(run)


def test_a_hung_later_attempt_is_not_tried_again(tmp_path: Path) -> None:
    run = run_script(tmp_path, ("fail", "hang", "ok"), "-AttemptSeconds", "2")
    try:
        assert (run.calls, len(run.children), run.exports) == (2, 1, ()), run.output
        assert run.returncode != 0
    finally:
        stop_children(run)


def test_two_hung_attempts_fail_the_step(tmp_path: Path) -> None:
    run = run_script(tmp_path, ("hang", "hang", "ok"), "-AttemptSeconds", "2")
    try:
        assert (run.calls, len(run.children)) == (2, 2), run.output
        assert run.returncode != 0
        assert f"vcpkg install failed for {TRIPLET} after 2 attempt(s)" in run.output
        assert not any(running(pid) for pid in run.children)
        assert run.exports == ()
    finally:
        stop_children(run)


def test_a_failed_attempt_is_tried_again(tmp_path: Path) -> None:
    run = run_script(tmp_path, ("fail", "ok"))
    assert (run.returncode, run.calls) == (0, 2), run.output
    assert "attempt 1 of 4 for x64-windows-static-md exited 7" in run.output


STOP_OF_A_FAILED_ATTEMPT = (
    ATTEMPT_STOP,
    f"if (-not $exited) {{ {ATTEMPT_STOP} }}",
)


def test_a_failed_attempt_is_stopped_with_the_child_it_left_before_the_retry(
    tmp_path: Path,
) -> None:
    run = run_script(tmp_path, ("failchild", "ok"))
    try:
        assert (run.returncode, run.calls, len(run.children)) == (0, 2, 1), run.output
        assert "attempt 1 of 4 for x64-windows-static-md exited 7" in run.output
        assert "still runs" not in run.output
        assert not running(run.children[0])
    finally:
        stop_children(run)


EXITED_ATTEMPT_WARNING = (
    '        Write-Warning "vcpkg install attempt $attempt of $Attempts '
    'for $Triplet exited $detail"'
)
EXITED_ATTEMPT_WARNING_BLOCK = f"    if ($exited) {{\n{EXITED_ATTEMPT_WARNING}\n    }}\n"


def test_a_terminating_warning_follows_cleanup(tmp_path: Path) -> None:
    """Stop a failed attempt's live child before honoring the warning preference."""
    stop = f"    try {{\n        {ATTEMPT_STOP}"
    for warn_before_stop in (False, True):
        case = tmp_path / str(warn_before_stop)
        case.mkdir()
        script = (
            mutant(
                case,
                EXITED_ATTEMPT_WARNING_BLOCK,
                "",
                (
                    f"        }}\n    }}\n{stop}",
                    f"        }}\n{EXITED_ATTEMPT_WARNING}\n    }}\n{stop}",
                ),
            )
            if warn_before_stop
            else SCRIPT
        )
        run = run_script(
            case, ("failchild",), "-Attempts", "1", "-WarningAction", "Stop", script=script
        )
        try:
            assert (run.calls, len(run.children)) == (1, 1), run.output
            assert run.returncode != 0, run.output
            expected_survivors = run.children if warn_before_stop else ()
            assert still_running_after_stop(run.children) == expected_survivors, run.output
        finally:
            stop_children(run)


def test_a_cleanup_error_survives_a_terminating_warning(tmp_path: Path) -> None:
    """The cleanup error and child PID take precedence over a terminating warning."""
    post_status = f"    {READ_POST_STOP_STATUS}"
    for warn_first in (False, True):
        case = tmp_path / str(warn_first)
        case.mkdir()
        changes = (
            (
                (EXITED_ATTEMPT_WARNING_BLOCK, ""),
                (post_status, EXITED_ATTEMPT_WARNING_BLOCK + post_status),
            )
            if warn_first
            else ()
        )
        script = mutant(
            case, "$member.Kill($true)", f"$member.Kill($true); {RAISE_OTHER}", *changes
        )
        run = run_script(
            case, ("failchild",), "-Attempts", "1", "-WarningAction", "Stop", script=script
        )
        try:
            assert (run.returncode, run.calls, len(run.children), run.exports) == (
                1,
                1,
                1,
                (),
            ), run.output
            if warn_first:
                assert f"WARNING: vcpkg install attempt 1 of 1 for {TRIPLET} exited 7" in run.output
                assert "Cleanup failed:" not in run.diagnostic
            else:
                assert f"Cleanup failed: could not stop vcpkg process {run.children[0]}:" in (
                    run.diagnostic
                )
                assert (
                    'Exception calling "Kill" with "1" argument(s): '
                    '"No process is associated with this object."' in run.diagnostic
                )
            assert not running(run.children[0])
        finally:
            stop_children(run)


def test_a_retry_next_to_the_child_of_a_failed_attempt_fails(tmp_path: Path) -> None:
    script = mutant(tmp_path, *STOP_OF_A_FAILED_ATTEMPT)
    work = tmp_path / "work"
    work.mkdir()
    run = run_script(work, ("failchild", "ok"), "-Attempts", "2", script=script)
    try:
        assert (run.calls, len(run.children), run.exports) == (2, 1, ()), run.output
        assert run.returncode != 0
        assert (
            f"vcpkg stand-in call 2: process {run.children[0]} of an earlier call still runs"
            in run.output
        )
    finally:
        stop_children(run)


def test_a_healthy_install_runs_once_and_exports_pkg_config(tmp_path: Path) -> None:
    run = run_script(tmp_path, ("ok",))
    assert (run.returncode, run.calls) == (0, 1), run.output
    assert "WARNING" not in run.output
    prefix = f"{tmp_path}/vcpkg/installed/{TRIPLET}"
    assert run.exports == (
        f"PKG_CONFIG={prefix}/tools/pkgconf/pkgconf.exe",
        f"PKG_CONFIG_PATH={prefix}/lib/pkgconfig",
    )
    pc = Path(prefix) / "lib" / "pkgconfig" / "zimg.pc"
    assert "stdc++" not in pc.read_text(encoding="utf-8")


VERSION_STATUS = (
    'if ($LASTEXITCODE -ne 0) {\n    throw "$pkgconf could not report the zimg version'
    ' (exit $LASTEXITCODE)"\n}\n'
)


def test_pkgconf_version_failure_prevents_exports(tmp_path: Path) -> None:
    for ignore_status in (False, True):
        case = tmp_path / str(ignore_status)
        case.mkdir()
        script = mutant(case, VERSION_STATUS, "") if ignore_status else SCRIPT
        run = run_mutant_attempt(case, script, mode="badversion")
        assert run.calls == 1, run.output
        if ignore_status:
            assert (run.returncode, len(run.exports)) == (0, 2), run.output
        else:
            assert (run.returncode, run.exports) == (1, ()), run.output
            assert "could not report the zimg version (exit 13)" in run.diagnostic
            assert "zimg 3.0.6 through" not in run.output


def test_attempts_stop_at_the_bound(tmp_path: Path) -> None:
    run = run_script(tmp_path, ("fail", "fail", "fail", "fail", "ok"))
    assert (run.calls, run.exports) == (4, ()), run.output
    assert run.returncode != 0
    assert f"vcpkg install failed for {TRIPLET} after 4 attempt(s)" in run.output


MIN_OUTAGE_ATTEMPTS = 3
RETRY_SLEEP = ("        Start-Sleep -Seconds $pause\n", "")


def test_the_retries_outlast_a_download_server_that_answers_503(tmp_path: Path) -> None:
    run = run_script(tmp_path, ("outage",) * 4, retry_pause=2, outage_seconds=15)
    assert (run.returncode, len(run.exports)) == (0, 2), run.output
    assert run.calls >= MIN_OUTAGE_ATTEMPTS, run.output
    assert "status code 503" in run.output
    waits = [f"Waiting {seconds} s before vcpkg install attempt" for seconds in (2, 6)]
    assert all(wait in run.output for wait in waits), run.output


def test_retries_without_a_pause_do_not_outlast_the_503(tmp_path: Path) -> None:
    script = mutant(tmp_path, *RETRY_SLEEP)
    run = run_script(tmp_path, ("outage",) * 4, script=script, retry_pause=2, outage_seconds=15)
    assert (run.calls, run.exports) == (4, ()), run.output
    assert run.returncode != 0


def test_a_late_failure_is_not_tried_a_third_time(tmp_path: Path) -> None:
    """The time already used counts: 39 s fits the 40 s limit, but not after the first 13 s."""
    limits = ("-AttemptSeconds", "20", "-StopSeconds", "20")
    run = run_script(tmp_path, ("fail", "fail", "ok"), *limits, retry_pause=13)
    assert (run.calls, run.exports) == (2, ()), run.output
    assert run.returncode != 0
    assert "Waiting 13 s before vcpkg install attempt 2 of 4" in run.output


def test_the_first_pause_is_cut_to_the_time_left(tmp_path: Path) -> None:
    seconds = 5
    limits = ("-AttemptSeconds", str(seconds), "-StopSeconds", str(seconds))
    run = run_script(tmp_path, ("fail", "ok"), *limits, retry_pause=300)
    assert (run.returncode, run.calls) == (0, 2), run.output
    wait = re.search(r"Waiting (\d+) s before vcpkg install attempt 2 of 4", run.output)
    assert wait is None or int(wait.group(1)) < 2 * seconds, run.output


def test_one_attempt_is_not_tried_again(tmp_path: Path) -> None:
    run = run_script(tmp_path, ("fail", "ok"), "-Attempts", "1")
    assert (run.calls, run.exports) == (1, ()), run.output
    assert run.returncode != 0
    assert f"vcpkg install failed for {TRIPLET} after 1 attempt(s)" in run.output


def test_bounds_outside_their_range_are_refused_by_name(tmp_path: Path) -> None:
    for name, value in (
        ("Attempts", "0"),
        ("Attempts", "6"),
        ("RetryPauseSeconds", "-1"),
        ("RetryPauseSeconds", "301"),
        ("AttemptSeconds", "0"),
        ("AttemptSeconds", "3601"),
        ("StopSeconds", "0"),
        ("StopSeconds", "601"),
    ):
        case = tmp_path / f"{name}-{value}"
        case.mkdir()
        run = run_script(case, ("ok",), f"-{name}", value, retry_pause=None)
        assert (run.calls, run.exports) == (0, ()), (name, value, run.output)
        assert run.returncode != 0, (name, value)
        assert f"Cannot validate argument on parameter '{name}'" in run.output, run.output


def test_bounds_at_the_edge_of_their_range_are_accepted(tmp_path: Path) -> None:
    for name, value in (
        ("Attempts", "5"),
        ("RetryPauseSeconds", "0"),
        ("RetryPauseSeconds", "300"),
        ("AttemptSeconds", "1"),
        ("AttemptSeconds", "3600"),
        ("StopSeconds", "1"),
        ("StopSeconds", "600"),
    ):
        case = tmp_path / f"{name}-{value}"
        case.mkdir()
        run = run_script(case, ("ok",), f"-{name}", value, retry_pause=None)
        assert (run.returncode, run.calls, len(run.exports)) == (0, 1, 2), (
            name,
            run.output,
        )
    raised_minimum = mutant(tmp_path, "[ValidateRange(1, 3600)]", "[ValidateRange(2, 3600)]")
    run = run_script(tmp_path, ("ok",), "-AttemptSeconds", "1", script=raised_minimum)
    assert run.returncode != 0 and run.calls == 0, run.output
    assert "Cannot validate argument on parameter 'AttemptSeconds'" in run.output


def test_the_defaults_of_the_limits_and_the_pause() -> None:
    script = SCRIPT.read_text(encoding="utf-8")
    assert "[int]$AttemptSeconds = 900," in script
    assert "[int]$Attempts = 4," in script
    assert "[int]$RetryPauseSeconds = 30," in script
    assert "[int]$StopSeconds = 60\n" in script
    assert "$PollMilliseconds = 2000\n" in script


# The planted wait writes this file in the stand-in's directory just before it blocks, so a
# time-out shows the step stalled in that wait and not before vcpkg started.
WAIT_MARKER = "unbounded-wait"
UNBOUNDED_WAIT = (
    "$Root.Process.WaitForExit([int][Math]::Min($PollMilliseconds, $left))",
    "$(Set-Content -LiteralPath (Join-Path $env:STUB_DIR "
    f"'{WAIT_MARKER}') -Value waiting; $Root.Process.WaitForExit())",
)


def test_an_attempt_without_a_time_limit_hangs_the_step(tmp_path: Path) -> None:
    script = mutant(tmp_path, *UNBOUNDED_WAIT)
    work = tmp_path / "work"
    work.mkdir()
    stub_dir = work / "stub"
    try:
        with pytest.raises(CommandTimedOut):
            run_script(
                work,
                ("hang", "ok"),
                "-AttemptSeconds",
                "2",
                script=script,
                timeout_seconds=10,
            )
        assert (stub_dir / WAIT_MARKER).is_file()
        children = recorded_children(stub_dir)
        assert len(children) == 1
        # The outer deadline stops the whole process group: the stand-in's child must be gone
        # before the cleanup below, which only removes what a failed run leaves behind.
        assert still_running_after_stop(children) == ()
    finally:
        for pid in recorded_children(stub_dir):
            if running(pid):
                with contextlib.suppress(OSError):
                    os.kill(pid, signal.SIGKILL)


KILL_OF_VCPKG_ALONE = ("$member.Kill($true)", "if ($member -eq $Root.Process) { $member.Kill() }")
# A 2 s attempt and one 4 s wait shared by its three children take 6 s, plus the start and exit
# of pwsh. One 4 s wait for each child takes at least 2 + 3 * 4 = 14 s.
SHARED_STOP_STEP_SECONDS = 11
ONE_WAIT_EACH = (
    "$left = [Math]::Max(0, $Seconds * 1000 - $clock.ElapsedMilliseconds)",
    "$left = $Seconds * 1000",
)


def stop_of_three_children(tmp_path: Path, *plants: tuple[str, str]) -> tuple[ScriptRun, float]:
    """Time a stop that leaves three children running."""
    script = mutant(tmp_path, *KILL_OF_VCPKG_ALONE, *plants)
    work = tmp_path / "work"
    work.mkdir()
    started = time.monotonic()
    run = run_script(
        work, ("hang3", "ok"), "-AttemptSeconds", "2", "-StopSeconds", "4", script=script
    )
    return run, time.monotonic() - started


def test_a_kill_of_vcpkg_alone_fails_on_its_children_within_one_shared_wait(
    tmp_path: Path,
) -> None:
    run, step_seconds = stop_of_three_children(tmp_path)
    try:
        assert (run.calls, len(run.children), run.exports) == (1, 3, ()), run.output
        assert run.returncode != 0
        assert step_seconds < SHARED_STOP_STEP_SECONDS, step_seconds
        named = re.search(r"process\(es\) ([0-9, ]+) of vcpkg still ran 4 s", run.diagnostic)
        assert named is not None, run.output
        assert sorted(int(pid) for pid in named.group(1).split(", ")) == sorted(run.children)
        assert all(running(pid) for pid in run.children)
    finally:
        stop_children(run)


def test_one_wait_for_each_process_overruns_the_shared_stop_time(tmp_path: Path) -> None:
    run, step_seconds = stop_of_three_children(tmp_path, ONE_WAIT_EACH)
    try:
        assert (run.calls, len(run.children), run.exports) == (1, 3, ()), run.output
        assert run.returncode != 0
        assert step_seconds >= SHARED_STOP_STEP_SECONDS, step_seconds
    finally:
        stop_children(run)


# Each plant raises from a .NET call as the kill itself would.
RAISE_WIN32 = '$null = [System.Diagnostics.Process]::Start("/no-such-program-for-the-test")'
RAISE_AGGREGATE = '[System.Threading.Tasks.Task]::FromException([Exception]::new("planted")).Wait()'
RAISE_OTHER = "[System.Diagnostics.Process]::new().Kill($true)"


WARN_ON_TREE_ERROR = (
    '            $Stop.Errors.Add("could not stop vcpkg process $($member.Id): $($_.Exception.Message)")',
    "            Write-Warning $_.Exception.Message",
)


def test_a_win32_stop_error_withholds_retry_after_the_target_exits(tmp_path: Path) -> None:
    """Demoting the planted error after a real kill lets the retry run."""
    for discard_after_exit in (False, True):
        case = tmp_path / str(discard_after_exit)
        case.mkdir()
        bypass = (WARN_ON_TREE_ERROR,) if discard_after_exit else ()
        script = mutant(case, "$member.Kill($true)", f"$member.Kill($true); {RAISE_WIN32}", *bypass)
        run = run_mutant_attempt(case, script, "-AttemptSeconds", "2", mode="hang3")
        try:
            assert (run.returncode, run.calls) == (
                (0, 2) if discard_after_exit else (1, 1)
            ), run.output
            assert (len(run.roots), len(run.children)) == (1, 3), run.output
            assert not any(running(pid) for pid in (*run.roots, *run.children))
            if not discard_after_exit:
                assert f"could not stop vcpkg process {run.roots[0]}" in run.diagnostic
                assert "An error occurred trying to start process" in run.diagnostic
        finally:
            stop_children(run)


def test_an_aggregate_stop_error_withholds_retry_even_after_the_root_exits(tmp_path: Path) -> None:
    for warn in (False, True):
        case = tmp_path / str(warn)
        case.mkdir()
        bypass = (WARN_ON_TREE_ERROR,) if warn else ()
        script = mutant(
            case, "$member.Kill($true)", f"$member.Kill($true); {RAISE_AGGREGATE}", *bypass
        )
        run = run_mutant_attempt(case, script, "-AttemptSeconds", "2")
        try:
            assert (run.returncode, run.calls) == ((0, 2) if warn else (1, 1)), run.output
            assert "One or more errors occurred. (planted)" in run.diagnostic
            assert len(run.children) == 1 and not running(run.children[0]), run.output
        finally:
            stop_children(run)


STOP_RESCAN = (
    "    Stop-NewMembers -Root $Root -Seen $Seen -Unidentified $Unidentified "
    "-Seconds $Seconds -Clock $clock -Stop $stop"
)
WINDOWS_STOP_SCAN = ("-IncludeExitedParents:$IsWindows", "-IncludeExitedParents:$true")
STAT_PARENT = "ParentId = [int]$fields[1]"
LATE_PARENT = (
    STAT_PARENT,
    "ParentId = $(if ($Id -eq $script:LatePid) { $Root.Process.Id } else { [int]$fields[1] })",
)
SPAWN_AFTER_FINAL_SCAN = """if ($member -eq $Root.Process) {
                New-Item -ItemType File -Path (Join-Path $env:STUB_DIR 'spawn-late') | Out-Null
                $ready = Join-Path $env:STUB_DIR 'late-ready'
                for ($i = 0; $i -lt 100 -and !(Test-Path $ready); $i++) {
                    Start-Sleep -Milliseconds 20
                }
                if (!(Test-Path $ready)) { throw "fixture late child did not start" }
                $script:LatePid = [int](Get-Content (Join-Path $env:STUB_DIR 'rootlate'))
                $member.Kill()
                if (!$member.WaitForExit(1000)) { throw "fixture parent did not exit" }
            }"""


def assert_late_child_outcome(tmp_path: Path, stop: str) -> None:
    """Run one late-child scenario through the stop's real wait."""
    # Emulate Windows' retained PPID with real Linux processes and waits. The
    # root's marker releases the late child only after the final scan.
    kill = SPAWN_AFTER_FINAL_SCAN
    if stop == "kill":
        kill += " else { $member.Kill($true) }"
    skip = ((STOP_RESCAN, ""),) if stop == "skip-scan" else ()
    script = mutant(
        tmp_path,
        "$member.Kill($true)",
        kill,
        LATE_PARENT,
        WINDOWS_STOP_SCAN,
        *skip,
    )
    if stop == "survive":
        run = run_mutant_attempt(
            tmp_path, script, "-AttemptSeconds", "2", mode="late", stop_seconds="2"
        )
    else:
        run = run_mutant_attempt(tmp_path, script, "-AttemptSeconds", "2", mode="late")
    try:
        assert (len(run.roots), run.children) == (2, ()), run.output
        late = run.roots[1]
        assert running(late) is (stop != "kill"), run.output
        if stop == "survive":
            assert (run.returncode, run.calls, run.exports) == (1, 1, ()), run.output
            assert f"process(es) {late} of vcpkg still ran 2 s" in run.diagnostic
        else:
            assert (run.returncode, run.calls) == (0, 2), run.output
    finally:
        stop_children(run)


def test_a_child_discovered_after_the_kills_joins_the_wait(tmp_path: Path) -> None:
    for stop in ("kill", "survive", "skip-scan"):
        case = tmp_path / stop
        case.mkdir()
        assert_late_child_outcome(case, stop)


WAIT_MEMBER = "            $exited = $member.WaitForExit([int]$left)"
ALLOW_LATE_EXIT = (
    WAIT_MEMBER,
    """            if ($member -eq $Root.Process) {
                New-Item -ItemType File -Path (Join-Path $env:STUB_DIR 'spawn-late') | Out-Null
            }
"""
    + WAIT_MEMBER
    + """
            if ($member -eq $Root.Process -and $exited) {
                $script:LatePid = [int](Get-Content (Join-Path $env:STUB_DIR 'child1'))
            }""",
)
WINDOWS_SETTLE = "if (-not $scanned -or -not $allExited -or -not $IsWindows)"


def test_a_parent_that_fails_to_stop_starts_a_child_during_the_wait(tmp_path: Path) -> None:
    """Removing the post-exit pass leaves the late child alive beside a failed step."""
    for settle_after_exit in (True, False):
        case = tmp_path / str(settle_after_exit)
        case.mkdir()
        # Real Linux processes and waits, with Windows PPID retention and settling
        # enabled by the plants. Only the wait releases the parent to spawn and exit.
        settle = (
            WINDOWS_SETTLE,
            WINDOWS_SETTLE.replace("-not $IsWindows", "$false" if settle_after_exit else "$true"),
        )
        script = mutant(
            case,
            "$member.Kill($true)",
            f"if ($member -eq $Root.Process) {{ {RAISE_WIN32} }} else {{ $member.Kill($true) }}",
            WINDOWS_STOP_SCAN,
            LATE_PARENT,
            ALLOW_LATE_EXIT,
            settle,
        )
        run = run_mutant_attempt(case, script, "-AttemptSeconds", "2", mode="late-exit")
        try:
            assert (run.returncode, run.calls, run.exports) == (1, 1, ()), run.output
            assert len(run.roots) == len(run.children) == 1, run.output
            assert f"could not stop vcpkg process {run.roots[0]}" in run.diagnostic
            assert not running(run.roots[0])
            assert running(run.children[0]) is not settle_after_exit
        finally:
            stop_children(run)


STOP_SCAN = (
    "        Add-ProcessTree -Root $Root -Seen $Seen -Unidentified $Unidentified "
    "-IncludeExitedParents:$IsWindows -Seconds $Seconds -Clock $Clock"
)
FINAL_SCAN = "    $null = Read-StopTree -Root"


def test_linux_stop_scans_do_not_compute_a_cim_timeout(tmp_path: Path) -> None:
    """Restoring the unconditional timeout call blocks cleanup and retry."""
    restore_call = (
        STOP_SCAN,
        "        $null = Get-StopScanTimeout -Seconds $Seconds -Clock $Clock\n" + STOP_SCAN,
    )
    for call_cim_timeout in (False, True):
        case = tmp_path / str(call_cim_timeout)
        case.mkdir()
        plant = (restore_call,) if call_cim_timeout else ()
        script = mutant(
            case,
            "    if ($null -eq $Clock) {",
            '    throw "planted CIM timeout call on Linux"\n    if ($null -eq $Clock) {',
            (FINAL_SCAN, "    $clock = [System.Diagnostics.Stopwatch]::new()\n" + FINAL_SCAN),
            *plant,
        )
        run = run_mutant_attempt(case, script, mode="fail")
        assert (run.returncode, run.calls) == ((1, 1) if call_cim_timeout else (0, 2)), run.output
        if call_cim_timeout:
            assert "post-kill process table read failed: planted CIM timeout call" in run.diagnostic


CIM_SCAN = "    if ($IsWindows) {\n        # Use the table as a shortlist."
ATTEMPT_LOOP = "for ($attempt = 1; $attempt -le $Attempts; $attempt++) {"
CIM_TIMEOUT_CASES = """function Get-Process {}
function Get-CimInstance {
    param($ClassName, $Property, [uint32]$OperationTimeoutSec)
    Write-Host "CIM timeout $OperationTimeoutSec"
}
foreach ($seconds in 1, 3, 7) {
    $clock = [System.Diagnostics.Stopwatch]::new()
    $null = Read-ProcessAncestry -Unidentified @{} -Seconds $seconds -Clock $clock
}
exit 0
"""


def test_windows_cim_timeout_uses_whole_seconds_between_one_and_five(tmp_path: Path) -> None:
    """Removing either clamp or rounding instead of flooring changes the CIM argument."""
    whole_seconds = "[Math]::Floor($left / 1000)"
    clamped = f"[Math]::Max(1, [Math]::Min(5, {whole_seconds}))"
    for name, expression, expected in (
        ("bounded", clamped, (1, 2, 5)),
        ("no-minimum", f"[Math]::Min(5, {whole_seconds})", (0, 2, 5)),
        ("rounded", clamped.replace("::Floor", "::Round"), (1, 3, 5)),
        ("no-maximum", f"[Math]::Max(1, {whole_seconds})", (1, 2, 6)),
    ):
        case = tmp_path / name
        case.mkdir()
        # Fixed 250 ms elapsed yields 0.75, 2.75 and 6.75 seconds remaining.
        plant = () if name == "bounded" else ((clamped, expression),)
        script = mutant(
            case,
            CIM_SCAN,
            CIM_SCAN.replace("$IsWindows", "$true"),
            (
                "$left = $Seconds * 1000 - $Clock.ElapsedMilliseconds",
                "$left = $Seconds * 1000 - 250",
            ),
            (ATTEMPT_LOOP, CIM_TIMEOUT_CASES + ATTEMPT_LOOP),
            *plant,
        )
        run = run_script(case, (), script=script)
        assert (run.returncode, run.calls) == (0, 0), run.output
        assert run.output.splitlines() == [f"CIM timeout {value}" for value in expected]


AGE_CHECK = "                if ($IsWindows -and\n                    (Test-OlderThanParent"
OLDER_CASES = """function Get-Process {
    foreach ($id in 728, 900, 901, 902, 903) {
        [pscustomobject]@{ Id = $id } | Add-Member -PassThru -MemberType ScriptMethod Dispose {}
    }
}
function Get-CimInstance {
    param($ClassName, $Property, $OperationTimeoutSec)
    foreach ($row in @(728, -60), @(900, 1), @(901, $null), @(902, -0.0005), @(903, -0.002)) {
        [pscustomobject]@{ ProcessId = $row[0]; ParentProcessId = 640
            CreationDate = if ($null -ne $row[1]) { $started.AddSeconds($row[1]) } }
    }
}
function Read-ProcessRecord {
    param($Process, $Unidentified, [switch]$HoldHandle, [switch]$IncludeParent)
    Write-Host "opened $($Process.Id)"
}
$started = Get-Date
$root = [pscustomobject]@{ Process = [pscustomobject]@{ Id = 640 }; StartTime = $started }
foreach ($scan in 1, 2) {
    Add-ProcessTree -Root $root -Seen @{} -Unidentified @{} -IncludeExitedParents
}
exit 0
"""


def test_a_process_older_than_its_recycled_parent_id_is_not_opened(tmp_path: Path) -> None:
    """A boot process keeps a dead parent's ID, which a vcpkg child can receive."""
    windows = tmp_path / "windows.ps1"
    text = SCRIPT.read_text(encoding="utf-8")
    windows.write_text(text.replace("$IsWindows", "$true"), encoding="utf-8")
    for name, plant, opened in (
        ("checked", (), ["900", "901", "902"]),
        (
            "unchecked",
            ((AGE_CHECK, AGE_CHECK.replace("$IsWindows", "$false")),),
            ["728", "900", "901", "902", "903"],
        ),
    ):
        case = tmp_path / name
        case.mkdir()
        plants = tuple((old.replace("$IsWindows", "$true"), new) for old, new in plant)
        script = mutant(case, ATTEMPT_LOOP, OLDER_CASES + ATTEMPT_LOOP, *plants, source=windows)
        run = run_script(case, (), script=script)
        assert (run.returncode, run.calls) == (0, 0), run.output
        assert re.findall(r"^opened (\d+)$", run.output, re.MULTILINE) == opened * 2
        reports = run.output.count("Not a child of vcpkg: process 728 was created")
        assert reports == (1 if name == "checked" else 0), run.output


SCAN_DEADLINE = "        if ($Clock.ElapsedMilliseconds -ge $Seconds * 1000) {"
LATE_SCAN = (
    SCAN_DEADLINE,
    '        if ($Phase -eq "post-kill") { Start-Sleep -Milliseconds 2100 }\n' + SCAN_DEADLINE,
)


def test_a_scan_that_returns_after_the_stop_deadline_withholds_retry(tmp_path: Path) -> None:
    """Removing the return-time check accepts an empty scan after the deadline."""
    for check_deadline in (True, False):
        case = tmp_path / str(check_deadline)
        case.mkdir()
        bypass = () if check_deadline else ((SCAN_DEADLINE, "        if ($false) {"),)
        script = mutant(case, *LATE_SCAN, *bypass)
        run = run_mutant_attempt(case, script, mode="fail", stop_seconds="2")
        assert (run.returncode, run.calls) == ((1, 1) if check_deadline else (0, 2)), run.output
        if check_deadline:
            assert "post-kill process table read failed: scan exceeded the 2 s" in run.diagnostic


POST_KILL_BUDGET_CHECK = """        if ($Clock.ElapsedMilliseconds -ge $deadline) {
            $Stop.Errors.Add("post-kill pass skipped: the ${Seconds} s stop budget is spent")
            $null = Wait-StoppedMembers -Stop $Stop -Seconds $Seconds -Clock $Clock -Unidentified $Unidentified
            return
        }
"""
INITIAL_KILLS = (
    "    Stop-Members -Members (@($Root) + @($Seen.Values)) "
    "-Root $Root -Unidentified $Unidentified -Stop $stop"
)


def test_a_late_final_scan_still_stops_the_tree_without_rescanning(tmp_path: Path) -> None:
    """Budgeting the first kills leaves processes live, and rescanning reads past the deadline."""
    late_final = (LATE_SCAN[0], LATE_SCAN[1].replace('"post-kill"', '"final"'))
    for name, changes in (
        ("fixed", ()),
        ("budgeted-kills", ((INITIAL_KILLS, INITIAL_KILLS + " -Clock $clock -Seconds $Seconds"),)),
        ("no-pass-check", ((POST_KILL_BUDGET_CHECK, ""),)),
    ):
        case = tmp_path / name
        case.mkdir()
        script = mutant(case, *late_final, DETACH_OUTPUT, *changes)
        run = run_mutant_attempt(
            case, script, "-AttemptSeconds", "2", mode="hang3", stop_seconds="2"
        )
        try:
            assert (run.returncode, run.calls, len(run.roots), len(run.children)) == (1, 1, 1, 3)
            if name == "budgeted-kills":
                assert running(run.roots[0]), run.output
                assert all(running(pid) for pid in run.children)
            else:
                assert not still_running_after_stop((*run.roots, *run.children)), run.output
            output = run.diagnostic
            assert "final process table read failed: scan exceeded the 2 s" in output
            assert ("post-kill process table read failed" in output) is (name == "no-pass-check")
            assert ("post-kill pass skipped: the 2 s stop budget is spent" in output) is (
                name != "no-pass-check"
            )
        finally:
            stop_children(run)


def test_a_post_kill_pass_scans_with_less_than_one_second_left(tmp_path: Path) -> None:
    """A whole-second guard skips a scan that has 500 ms of budget left."""
    scan_marker = (
        STOP_SCAN,
        '        if ($Phase -eq "post-kill") { Write-Host "planted post-kill scan reached" }\n'
        + STOP_SCAN,
    )
    for require_whole_second in (False, True):
        case = tmp_path / str(require_whole_second)
        case.mkdir()
        whole_second = (
            POST_KILL_BUDGET_CHECK,
            POST_KILL_BUDGET_CHECK.replace("-ge $deadline", "-ge ($deadline - 1000)"),
        )
        changes = (whole_second,) if require_whole_second else ()
        stop_clock = (
            FINAL_SCAN,
            "    $clock = [System.Diagnostics.Stopwatch]::new()\n" + FINAL_SCAN,
        )
        script = mutant(
            case,
            *stop_clock,
            ("$deadline = $Seconds * 1000", "$deadline = $Clock.ElapsedMilliseconds + 500"),
            scan_marker,
            *changes,
        )
        run = run_mutant_attempt(case, script, mode="fail", stop_seconds="2")
        assert ("planted post-kill scan reached" in run.output) is not require_whole_second
        assert (run.returncode, run.calls) == (
            (1, 1) if require_whole_second else (0, 2)
        ), run.output


def test_a_stop_error_that_leaves_a_process_running_fails_the_step(
    tmp_path: Path,
) -> None:
    # The plant replaces the kill of each child process of vcpkg, so the wait meets it running.
    # vcpkg itself is stopped: its output is the step's, and a live vcpkg would hold it open.
    script = mutant(
        tmp_path,
        KILL_OF_VCPKG_ALONE[0],
        f"if ($member -eq $Root.Process) {{ $member.Kill() }} else {{ {RAISE_WIN32} }}",
    )
    work = tmp_path / "work"
    work.mkdir()
    run = run_script(
        work, ("hang", "ok"), "-AttemptSeconds", "2", "-StopSeconds", "2", script=script
    )
    try:
        assert (run.calls, len(run.children), run.exports) == (1, 1, ()), run.output
        assert run.returncode != 0
        assert "An error occurred trying to start process" in run.diagnostic
        named = re.search(r"process\(es\) ([0-9, ]+) of vcpkg still ran 2 s", run.diagnostic)
        assert named is not None, run.output
        assert named.group(1) == str(run.children[0])
    finally:
        stop_children(run)


def test_any_other_error_of_the_stop_fails_the_step(tmp_path: Path) -> None:
    script = mutant(tmp_path, "$member.Kill($true)", f"$member.Kill($true); {RAISE_OTHER}")
    work = tmp_path / "work"
    work.mkdir()
    run = run_script(work, ("hang", "ok"), "-AttemptSeconds", "2", script=script)
    try:
        assert (run.calls, run.exports) == (1, ()), run.output
        assert run.returncode != 0
        assert (
            'Exception calling "Kill" with "1" argument(s): "No process is associated'
            in run.diagnostic
        )
    finally:
        stop_children(run)


READ_PRE_STOP_STATUS = "$preStatus = Read-ExitStatus -Process $process"
READ_POST_STOP_STATUS = "$postStatus = Read-ExitStatus -Process $process"
HAS_EXITED_GETTER = "        $hasExited = $Process.get_HasExited()"
EXIT_CODE_GETTER = "        $exitCode = if ($hasExited) { $Process.get_ExitCode() }"
UNASSOCIATED_PROCESS = "[System.Diagnostics.Process]::new()"


def status_read_with_fault(read: str, condition: str = "$true") -> str:
    """Limit a getter fault to one call site and the chosen attempts."""
    assignment, invocation = read.split(" = ", 1)
    return f"{assignment} = & {{ $fixtureStatusFault = {condition}; {invocation} }}"


def status_getter_fault(anchor: str, getter: str) -> tuple[str, str]:
    """Make the guarded read exercise a real exception from the CLR getter."""
    fault = (
        f"        if ($fixtureStatusFault) {{ $null = {UNASSOCIATED_PROCESS}.get_{getter}() }}\n"
    )
    return anchor, fault + anchor


def raw_status_fault(process: str, getter: str) -> str:
    """Read the raw property and surface the CLR error if PowerShell swallows it."""
    return (
        f"(& {{ {process} = {UNASSOCIATED_PROCESS}; "
        f"{process}.{getter} ?? {process}.get_{getter}() }})"
    )


def test_an_unknown_pre_stop_status_still_cleans_up_and_retries(tmp_path: Path) -> None:
    """A terminating pre-stop getter bypasses the cleanup of a held child."""
    fault = status_getter_fault(EXIT_CODE_GETTER, "ExitCode")
    for raw in (False, True):
        case = tmp_path / str(raw)
        case.mkdir()
        read = (
            f"$preStatus = @{{ Exited = $true; ExitCode = {raw_status_fault('$process', 'ExitCode')} }}"
            if raw
            else status_read_with_fault(READ_PRE_STOP_STATUS, "$attempt -eq 1")
        )
        script = mutant(case, READ_PRE_STOP_STATUS, read, fault)
        run = run_mutant_attempt(case, script, mode="failchild")
        try:
            assert len(run.children) == 1, run.output
            assert running(run.children[0]) is raw, run.output
            assert (run.returncode, run.calls) == ((1, 1) if raw else (0, 2)), run.output
            assert ("exited with unknown status" in run.diagnostic) is not raw, run.output
            assert "No process is associated with this object" in run.diagnostic
        finally:
            stop_children(run)


def test_the_terminal_error_keeps_a_recovered_pre_stop_status_error(tmp_path: Path) -> None:
    """The last attempt's reason includes the failed read and the recovered zero exit code."""
    fault = status_getter_fault(EXIT_CODE_GETTER, "ExitCode")
    pre_error = "    $preStatusError = if ($exited) { $preStatus.Error }"
    read_error = "No process is associated with this object"
    for preserve_error in (True, False):
        case = tmp_path / str(preserve_error)
        case.mkdir()
        changes = () if preserve_error else ((pre_error, "    $preStatusError = $null"),)
        script = mutant(
            case,
            READ_PRE_STOP_STATUS,
            status_read_with_fault(READ_PRE_STOP_STATUS),
            fault,
            *changes,
        )
        run = run_script(case, ("ok",), "-Attempts", "1", script=script)
        assert (run.returncode, run.calls) == (1, 1), run.output
        terminal = run.diagnostic.partition("Last attempt ")[2].partition("\n")[0]
        assert (read_error in terminal) is preserve_error, run.output
        if preserve_error:
            assert terminal.startswith("exited with unknown status"), terminal
            assert "could not read vcpkg exit status:" in terminal, terminal
            assert "read after the stop: exit code 0" in terminal, terminal
        else:
            assert terminal == "exited 0", terminal


def test_the_terminal_reason_reports_both_status_read_errors_once(tmp_path: Path) -> None:
    """The last attempt's reason names each failed exit-status read once."""
    script = mutant(
        tmp_path,
        READ_PRE_STOP_STATUS,
        status_read_with_fault(READ_PRE_STOP_STATUS),
        (READ_POST_STOP_STATUS, status_read_with_fault(READ_POST_STOP_STATUS)),
        status_getter_fault(EXIT_CODE_GETTER, "ExitCode"),
    )
    run = run_script(tmp_path, ("ok",), "-Attempts", "1", script=script)
    assert (run.returncode, run.calls) == (1, 1), run.output
    terminal = run.diagnostic.partition("Last attempt ")[2].partition("\n")[0]
    assert terminal.startswith("exited with unknown status"), terminal
    assert "read after the stop failed:" in terminal, terminal
    read_error = "No process is associated with this object"
    expected_error_count = 2
    assert terminal.count(read_error) == expected_error_count, terminal


def test_the_terminal_status_keeps_the_exit_code_read_before_cleanup(tmp_path: Path) -> None:
    """A failed post-stop read preserves the code from the successful pre-stop read."""
    fallback = """    } elseif ($exited -and $null -ne $preStatus.ExitCode) {
        "exited $($preStatus.ExitCode)"
"""
    read_error = "No process is associated with this object"
    for keep_code in (True, False):
        case = tmp_path / str(keep_code)
        case.mkdir()
        changes = () if keep_code else ((fallback, ""),)
        script = mutant(
            case,
            READ_POST_STOP_STATUS,
            status_read_with_fault(READ_POST_STOP_STATUS),
            status_getter_fault(EXIT_CODE_GETTER, "ExitCode"),
            *changes,
        )
        run = run_script(case, ("fail",), "-Attempts", "1", script=script)
        assert (run.returncode, run.calls) == (1, 1), run.output
        assert f"attempt 1 of 1 for {TRIPLET} exited 7" in run.output
        terminal = run.diagnostic.partition("Last attempt ")[2].partition("\n")[0]
        expected = "exited 7" if keep_code else "exited with unknown status"
        assert terminal.startswith(f"{expected} (could not read vcpkg exit status:"), terminal
        assert terminal.count(read_error) == 1, terminal


def test_an_unknown_post_stop_status_is_not_read_again(tmp_path: Path) -> None:
    """A second getter at the race check hides the original post-stop status error."""
    fault = status_getter_fault(HAS_EXITED_GETTER, "HasExited")
    for raw in (False, True):
        case = tmp_path / str(raw)
        case.mkdir()
        changes = (
            ((ZERO_EXIT_RACE, f"$raced = {raw_status_fault('$process', 'ExitCode')} -eq 0"),)
            if raw
            else ()
        )
        script = mutant(
            case,
            READ_POST_STOP_STATUS,
            status_read_with_fault(READ_POST_STOP_STATUS),
            fault,
            *changes,
        )
        run = run_mutant_attempt(case, script, "-AttemptSeconds", "2", "-Attempts", "1")
        try:
            assert (run.returncode, run.calls) == (1, 1), run.output
            assert ("could not read vcpkg exit status" in run.diagnostic) is not raw, run.output
            assert ("get_ExitCode" in run.output) is raw, run.output
        finally:
            stop_children(run)


def test_an_exit_status_error_preserves_the_cleanup_error(tmp_path: Path) -> None:
    """An unguarded status read hides the stop failure and process ID."""
    for guard_status in (True, False):
        case = tmp_path / str(guard_status)
        case.mkdir()
        read = (
            status_read_with_fault(READ_POST_STOP_STATUS)
            if guard_status
            else 'throw "planted exit-status read error"'
        )
        script = mutant(
            case,
            "$member.Kill($true)",
            f"$member.Kill($true); {RAISE_OTHER}",
            (READ_POST_STOP_STATUS, read),
            (
                HAS_EXITED_GETTER,
                '        if ($fixtureStatusFault) { throw "planted exit-status read error" }\n'
                + HAS_EXITED_GETTER,
            ),
        )
        run = run_mutant_attempt(case, script, "-AttemptSeconds", "2", mode="hang3")
        try:
            assert (run.returncode, run.calls, len(run.roots)) == (1, 1, 1), run.output
            output = run.diagnostic
            assert "planted exit-status read error" in output
            assert (
                "could not read vcpkg exit status: planted exit-status read error" in output
            ) is (guard_status)
            cleanup = f"Cleanup failed: could not stop vcpkg process {run.roots[0]}:"
            assert (cleanup in output) is guard_status
            assert ("No process is associated with this object" in output) is guard_status
        finally:
            stop_children(run)


def test_an_install_without_the_triplet_on_pkgconf_fails(tmp_path: Path) -> None:
    script = mutant(tmp_path, '"pkgconf:$Triplet"', "'pkgconf'")
    work = tmp_path / "work"
    work.mkdir()
    run = run_script(work, ("ok", "ok"), "-Attempts", "2", script=script)
    assert (run.calls, run.exports) == (2, ()), run.output
    assert run.returncode != 0
    assert f"unexpected arguments: install zimg:{TRIPLET} pkgconf\n" in run.output


@contextmanager
def unrelated_tree(tmp_path: Path) -> Iterator[tuple[int, int]]:
    """Start an isolated parent and child with a deadline independent of the test script."""
    pwsh_or_skip()
    bash = shutil.which("bash")
    assert bash is not None
    pids = tmp_path / "unrelated-pids"
    ready = tmp_path / "unrelated-ready"
    argv = [
        bash,
        "-c",
        'sleep 30 & printf "%s %s\\n" "$$" "$!" >"$1"; touch "$2"; wait',
        "unrelated",
        str(pids),
        str(ready),
    ]
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            run_command,
            argv,
            allowed_executables=[bash],
            env={"PATH": os.environ.get("PATH", "")},
            timeout_seconds=35.0,
        )
        for _ in range(100):
            if ready.exists() or future.done():
                break
            time.sleep(0.02)
        if future.done():
            future.result(timeout=0)
        assert ready.exists(), "unrelated process did not start"
        parent, child = (int(pid) for pid in pids.read_text(encoding="utf-8").split())
        try:
            assert running(parent) and running(child)
            yield parent, child
        finally:
            for pid in (child, parent):
                if running(pid):
                    with contextlib.suppress(OSError):
                        os.kill(pid, signal.SIGKILL)
            future.result(timeout=5)


def stale_member(pid: int) -> str:
    """Plant a held PID once with a start tick that predates the replacement."""
    return (
        "    if (!$script:StaleMemberPlanted) {\n"
        "        $script:StaleMemberPlanted = $true\n"
        f"        $replacement = Get-Process -Id {pid}\n"
        f"        $Seen[{pid}] = [pscustomobject]@{{ Process = $replacement; "
        "StartTime = (Read-LinuxProcessRecord -Id $replacement.Id).StartTime - 1 }\n"
        "    }\n"
    )


LIVE_SEED = """        if ($null -ne $liveStart -and $liveStart -eq $entry.StartTime -and -not $current.Exited) {
            if ($IsWindows -or (Test-LinuxWalkParent -Entry $entry -Unidentified $Unidentified)) {
                $entry
            }
        }"""
PID_ONLY_SEED = """        if ($null -ne $liveStart) {
            [pscustomobject]@{ Process = $current.Process; StartTime = $liveStart }
        }"""
STOP_MEMBERS = "    Stop-Members -Members (@($Root) + @($Seen.Values))"
KILL_IDENTITY_CHECK = """            if (-not $useLaunchObject -and -not (Test-ProcessIdentity -Entry $entry -Unidentified $Unidentified)) {
                continue
            }"""
BASELINE_GENERATION = "    $generation = @($Root.Id) + @($Seen.Keys)"
BASELINE = os.environ.get("VMAFX_ZIMG_BASELINE")


def run_mutant_attempt(
    tmp_path: Path, script: Path, *args: str, mode: str = "hang", stop_seconds: str = "20"
) -> ScriptRun:
    """Give cleanup scans 20 seconds by default and allow a second stand-in call."""
    work = tmp_path / "work"
    work.mkdir()
    return run_script(work, (mode, "ok"), *args, "-StopSeconds", stop_seconds, script=script)


def test_recycled_pid_does_not_seed_the_walk(tmp_path: Path) -> None:
    # The optional c6b79de726 baseline seed is a positive control. It passes
    # when the old script reproduces the bug by killing the unrelated tree.
    seeds = ("identity", "pid-only", "baseline") if BASELINE else ("identity", "pid-only")
    for seed in seeds:
        case = tmp_path / seed
        case.mkdir()
        with unrelated_tree(case) as (parent, child):
            if seed == "baseline":
                assert BASELINE is not None
                script = mutant(
                    case,
                    BASELINE_GENERATION,
                    f"    $Seen[{parent}] = Get-Process -Id {parent}\n{BASELINE_GENERATION}",
                    source=Path(BASELINE),
                )
            else:
                scan = "    $snapshot = Read-ProcessAncestry -Unidentified $Unidentified"
                seed_plant = (scan, stale_member(parent) + scan)
                bypass = ((LIVE_SEED, PID_ONLY_SEED),) if seed == "pid-only" else ()
                script = mutant(case, *seed_plant, *bypass)
            run = run_mutant_attempt(case, script, "-AttemptSeconds", "2")
            try:
                assert (run.returncode, run.calls) == (0, 2), run.output
                # The PID-only plant kills the child. Its waiting parent can then exit.
                if seed != "pid-only":
                    assert running(parent) is (seed == "identity")
                assert running(child) is (seed == "identity")
            finally:
                stop_children(run)


def test_stop_rechecks_the_identity_before_killing(tmp_path: Path) -> None:
    for check_identity in (True, False):
        case = tmp_path / str(check_identity)
        case.mkdir()
        with unrelated_tree(case) as (parent, child):
            member_plant = (STOP_MEMBERS, stale_member(parent) + STOP_MEMBERS)
            bypass = () if check_identity else ((KILL_IDENTITY_CHECK, ""),)
            script = mutant(case, *member_plant, *bypass)
            run = run_mutant_attempt(case, script, "-AttemptSeconds", "2")
            try:
                assert (run.returncode, run.calls) == (0, 2), run.output
                assert (running(parent), running(child)) == (check_identity, check_identity)
            finally:
                stop_children(run)


STAT_READ = '    $stat = [IO.File]::ReadAllText("/proc/$Id/stat")'
ROOT_RECORD = "    $rootRecord = Read-ProcessRecord"
SECOND_STAT_READ = (
    "    $startTick = [uint64]$fields[19]",
    """    $startTick = [uint64]$fields[19]
    if ($Id -eq $script:ReplacementPid) {
        $fresh = Read-RecycledStat -Id $Id
        $freshFields = $fresh.Substring($fresh.LastIndexOf([char]41) + 1).Trim() -split '\\s+'
        $startTick = [uint64]$freshFields[19]
    }""",
)


def recycled_stat_fixture(pid: int) -> str:
    """Return the old record once, then the live replacement's actual stat."""
    return f"""$script:ReplacementPid = {pid}
function Read-RecycledStat {{
    param([int]$Id)
{STAT_READ}
    if ($Id -eq $script:FixtureRootPid -or
        ($Id -eq $script:ReplacementPid -and !$script:OldStatRead)) {{
        $fields = $stat.Substring($stat.LastIndexOf([char]41) + 1).Trim() -split '\\s+'
        if ($Id -eq $script:FixtureRootPid) {{
            $fields[19] = 2
        }} else {{
            $script:OldStatRead = $true
            $fields[1] = $script:FixtureRootPid
            $fields[19] = 1
        }}
        return "$Id (fixture ) name) $($fields -join ' ')"
    }}
    $stat
}}
"""


def assert_recycled_candidate_outcome(tmp_path: Path, split_read: bool) -> None:
    """Check that the unrelated tree is only killed with the split read."""
    with unrelated_tree(tmp_path) as (parent, child):
        # The old record claims this root's PID but predates it. The live
        # replacement is newer and names a different parent.
        declaration = "function Read-LinuxProcessRecord {"
        fixture = recycled_stat_fixture(parent) + declaration
        split = (SECOND_STAT_READ,) if split_read else ()
        script = mutant(
            tmp_path,
            STAT_READ,
            "    $stat = Read-RecycledStat -Id $Id",
            (declaration, fixture),
            (ROOT_RECORD, "    $script:FixtureRootPid = $process.Id\n" + ROOT_RECORD),
            *split,
        )
        run = run_mutant_attempt(tmp_path, script, "-AttemptSeconds", "2", mode="hang3")
        try:
            assert (run.returncode, run.calls) == (0, 2), run.output
            assert (running(parent), running(child)) == (not split_read, not split_read)
        finally:
            stop_children(run)


def test_a_split_candidate_read_can_attach_a_recycled_pid(tmp_path: Path) -> None:
    for split_read in (False, True):
        case = tmp_path / str(split_read)
        case.mkdir()
        assert_recycled_candidate_outcome(case, split_read)


TABLE_READ = "    foreach ($candidate in Get-Process -ErrorAction Stop) {"
SECOND_READ_THROWS = (
    TABLE_READ,
    """    $script:TableReads++
    if ($script:TableReads -eq 2) { throw "planted table read error" }
""" + TABLE_READ,
)
READ_COUNTER = (
    "function Read-ProcessAncestry {",
    "$script:TableReads = 0\nfunction Read-ProcessAncestry {",
)
POLL_ABORTS = ("        $waitError = $_.Exception.Message", "        throw")
STOP_ABORTS = (
    '        $Stop.Errors.Add("$Phase process table read failed: $($_.Exception.Message)")',
    '        throw "$Phase process table read failed: $($_.Exception.Message)"',
)
# Ends the attempt right after its first complete poll read, whatever the clock says.
ONE_POLL = (
    """            Add-ProcessTree -Root $Root -Seen $Seen -Unidentified $Unidentified
        }
        catch {
            throw "poll process table read failed""",
    """            Add-ProcessTree -Root $Root -Seen $Seen -Unidentified $Unidentified
            return $false
        }
        catch {
            throw "poll process table read failed""",
)
DETACH_OUTPUT = (
    " -NoNewWindow -PassThru",
    " -PassThru -RedirectStandardOutput (Join-Path $env:STUB_DIR 'vcpkg-out')"
    " -RedirectStandardError (Join-Path $env:STUB_DIR 'vcpkg-err')",
)


def test_process_table_read_failure_still_stops_the_tree(tmp_path: Path) -> None:
    # A plant that aborts cleanup leaves vcpkg live. Keep its pipes separate
    # so the harness can observe the step's error and then tear down the stand-in.
    # The second read is the planted one. The final case ends the attempt after one poll read,
    # so its second read is the stop's. Neither case depends on how fast the machine is: the
    # attempt limit is far above the two polls.
    seconds = "60"
    for phase, abort, ending in (("poll", POLL_ABORTS, ()), ("final", STOP_ABORTS, (ONE_POLL,))):
        for cleanup in (True, False):
            case = tmp_path / f"{phase}-{cleanup}"
            case.mkdir()
            plant = () if cleanup else (abort,)
            # A root-only kill makes the recorded children depend on the held-member stops.
            root_only = (
                "$member.Kill($true)",
                "if ($member -eq $Root.Process) { $member.Kill() } else { $member.Kill($true) }",
            )
            script = mutant(
                case,
                *SECOND_READ_THROWS,
                READ_COUNTER,
                root_only,
                DETACH_OUTPUT,
                *ending,
                *plant,
            )
            run = run_mutant_attempt(case, script, "-AttemptSeconds", seconds, mode="hang3")
            try:
                assert (run.calls, len(run.roots), len(run.children)) == (1, 1, 3), run.output
                assert run.returncode != 0
                output = run.diagnostic
                assert f"{phase} process table read failed: planted table read error" in output
                assert [running(pid) for pid in (*run.roots, *run.children)] == [not cleanup] * 4
                if cleanup and phase == "final":
                    assert f"Last attempt ran past {seconds} s (exit code " in output
            finally:
                stop_children(run)


TERMINAL_REASON = (
    '    $failure = "vcpkg install failed for $Triplet after $attempt attempt(s). Last attempt $reason"',
    '    $failure = "vcpkg install failed for $Triplet after $attempt attempt(s)"',
)


def test_terminal_error_names_the_last_attempt(tmp_path: Path) -> None:
    for mode, reason in (("hang", "ran past 2 s (exit code 137)"), ("fail", "exited 7")):
        for report_reason in (True, False):
            case = tmp_path / f"{mode}-{report_reason}"
            case.mkdir()
            script = SCRIPT if report_reason else mutant(case, *TERMINAL_REASON)
            run = run_mutant_attempt(
                case, script, "-AttemptSeconds", "2", "-Attempts", "1", mode=mode
            )
            try:
                assert (run.calls, run.exports) == (1, ()), run.output
                assert run.returncode != 0
                output = run.diagnostic
                assert (f"Last attempt {reason}" in output) is report_reason
            finally:
                stop_children(run)


LINUX_READ = "            return Read-LinuxProcessRecord -Id $Process.Id"


def test_a_reaped_launched_root_allows_retry(tmp_path: Path) -> None:
    """Reap the failed root before its stat record is opened, or before it is read."""
    for name in ("before-open", "between-open-and-read"):
        opened = name == "between-open-and-read"
        case = tmp_path / name
        case.mkdir()
        hold = '$early = [IO.File]::OpenRead("/proc/$($Process.Id)/stat")' if opened else ""
        read = "$null = $early.ReadByte()" if opened else ""
        script = mutant(
            case,
            LINUX_READ,
            f"""            if ($HoldHandle -and $attempt -eq 1) {{
                {hold}
                New-Item -ItemType File -Path (Join-Path $env:STUB_DIR 'release-fail') | Out-Null
                if (!$Process.WaitForExit(5000)) {{ throw "fixture root did not exit" }}
                {read}
            }}
""" + LINUX_READ,
            (
                ATTEMPT_LOOP,
                "New-Item -ItemType File -Path (Join-Path $env:STUB_DIR 'hold-fail') | Out-Null\n"
                + ATTEMPT_LOOP,
            ),
        )
        run = run_mutant_attempt(case, script, mode="fail")
        assert (run.returncode, run.calls) == (0, 2), f"{name}: {run.output}"
        assert "exited 7" in run.diagnostic, name
        assert "could not verify identity" not in run.diagnostic, name


MISSING_ROOT_STAT = (
    LINUX_READ,
    """            if ($HoldHandle -and $attempt -eq 1 -and !$Process.HasExited) {
                throw [System.IO.DirectoryNotFoundException]::new("planted missing proc entry")
            }
""" + LINUX_READ,
)


def test_a_missing_stat_for_a_live_launched_root_withholds_retry(tmp_path: Path) -> None:
    """Keep the identity failure when a missing stat record cannot confirm exit."""
    anchor, plant = MISSING_ROOT_STAT
    planted = '[System.IO.DirectoryNotFoundException]::new("planted missing proc entry")'
    assert planted in plant
    errors = {
        "no-directory": planted,
        "no-such-process": '[System.IO.IOException]::new("planted missing proc entry", 3)',
    }
    for name, error in errors.items():
        case = tmp_path / name
        case.mkdir()
        script = mutant(case, anchor, plant.replace(planted, error))
        run = run_mutant_attempt(case, script, "-AttemptSeconds", "2", mode="rootonly")
        try:
            assert (run.returncode, run.calls) == (1, 1), f"{name}: {run.output}"
            assert len(run.roots) == 1, f"{name}: {run.output}"
            assert f"could not verify identity of vcpkg process {run.roots[0]}" in run.diagnostic
            assert "planted missing proc entry" in run.diagnostic, name
        finally:
            stop_children(run)


def test_a_missing_stat_and_status_error_are_reported_together(tmp_path: Path) -> None:
    """An unguarded check in the missing-stat handler drops the identity error."""
    call = "$status = Read-ExitStatus -Process $Process"
    fault = status_getter_fault(HAS_EXITED_GETTER, "HasExited")
    for raw in (False, True):
        case = tmp_path / str(raw)
        case.mkdir()
        read = (
            f"$status = @{{ Exited = {raw_status_fault('$Process', 'HasExited')} }}"
            if raw
            else status_read_with_fault(call)
        )
        script = mutant(case, *MISSING_ROOT_STAT, (call, read), fault, DETACH_OUTPUT)
        run = run_mutant_attempt(case, script, "-AttemptSeconds", "2", mode="rootonly")
        try:
            assert (run.returncode, run.calls, len(run.roots)) == (1, 1, 1), run.output
            detail = (
                f"could not verify identity of vcpkg process {run.roots[0]}: "
                "planted missing proc entry | could not read vcpkg exit status: "
                'Exception calling "get_HasExited"'
            )
            assert (detail in run.diagnostic) is not raw, run.output
            assert "No process is associated with this object" in run.diagnostic
        finally:
            stop_children(run)


ROOT_IDENTITY_REASONS = (
    LINUX_READ,
    """            if ($HoldHandle) {
                $script:FixtureRootPid = $Process.Id
                throw "planted launch identity failure"
            }
            if ($Process.Id -eq $script:FixtureRootPid -and $script:FixtureLaterReason) {
                throw "planted scan identity failure $script:FixtureLaterReason"
            }
""" + LINUX_READ,
)


def test_identity_failures_keep_the_first_and_bound_later_reasons(tmp_path: Path) -> None:
    """Later process-table reads preserve launch context and record bounded detail."""
    writer = "    if (-not $Unidentified.ContainsKey($Id)) {"
    overwrite = (
        writer,
        "    $Unidentified[$Id] = @{ Reasons = @($Reason); More = 0 }\n    return\n" + writer,
    )
    for name, sequence, changes in (
        ("fixed", "1", ()),
        ("overwrite", "1", (overwrite,)),
        ("boundary", "1, 1, 2, 3, 4, 5", ()),
    ):
        case = tmp_path / name
        case.mkdir()
        scan = (
            TABLE_READ,
            f"""    if (-not $script:FixtureScanPlanted) {{
        $script:FixtureScanPlanted = $true
        $fixtureRoot = Find-ProcessById -Id $script:FixtureRootPid
        foreach ($index in @({sequence})) {{
            $script:FixtureLaterReason = $index
            $null = Read-ProcessRecord -Process $fixtureRoot -Unidentified $Unidentified
        }}
        $script:FixtureLaterReason = $null
    }}
""" + TABLE_READ,
        )
        script = mutant(case, *ROOT_IDENTITY_REASONS, scan, *changes)
        run = run_mutant_attempt(case, script, "-AttemptSeconds", "2", mode="rootonly")
        try:
            assert (run.returncode, run.calls, len(run.roots)) == (1, 1, 1), run.output
            prefix = f"could not verify identity of vcpkg process {run.roots[0]}: "
            first = "planted launch identity failure"
            later = [f"planted scan identity failure {index}" for index in range(1, 6)]
            assert (prefix + first in run.diagnostic) is (name != "overwrite"), run.output
            if name == "boundary":
                expected = " | ".join([first, *later[:3]]) + " (+2 more)"
                assert prefix + expected in run.diagnostic, run.output
                assert all(message not in run.diagnostic for message in later[3:]), run.output
            elif name == "fixed":
                assert prefix + " | ".join((first, later[0])) in run.diagnostic, run.output
            else:
                assert prefix + later[0] in run.diagnostic, run.output
        finally:
            stop_children(run)


ROOT_IDENTITY_FAILURE = (
    LINUX_READ,
    """            if ($HoldHandle -and !$Process.HasExited) {
                throw "planted launched root start time read error"
            }
""" + LINUX_READ,
)


def test_the_launched_root_is_stopped_when_its_start_time_read_fails(tmp_path: Path) -> None:
    """Requiring the missing identity for the root's stop leaves it running."""
    for use_launch_object in (True, False):
        case = tmp_path / str(use_launch_object)
        case.mkdir()
        bypass = (
            ()
            if use_launch_object
            else (
                (
                    "$useLaunchObject = $entry -eq $Root -and $null -eq $entry.StartTime",
                    "$useLaunchObject = $false",
                ),
            )
        )
        script = mutant(case, *ROOT_IDENTITY_FAILURE, DETACH_OUTPUT, *bypass)
        run = run_mutant_attempt(case, script, "-AttemptSeconds", "2", mode="rootonly")
        try:
            assert (run.returncode, run.calls, run.exports) == (1, 1, ()), run.output
            assert len(run.roots) == 1, run.output
            assert f"could not verify identity of vcpkg process {run.roots[0]}" in run.diagnostic
            assert "planted launched root start time read error" in run.diagnostic
            assert running(run.roots[0]) is not use_launch_object
        finally:
            stop_children(run)


WAIT_FOR_FIXTURE_ROOT = """                $ready = Join-Path $env:STUB_DIR 'root1'
                for ($i = 0; $i -lt 100 -and !(Test-Path $ready); $i++) {
                    Start-Sleep -Milliseconds 20
                }
                if (!(Test-Path $ready)) { throw "fixture root did not start" }
"""


def test_strict_mode_still_stops_the_root_when_its_start_time_read_fails(tmp_path: Path) -> None:
    """A caller's strict mode must let cleanup use the original launch object."""
    guarded = "$rootStartTime = if ($null -ne $rootRecord) { $rootRecord.StartTime }"
    root = "$root = [pscustomobject]@{ Process = $process; StartTime = "
    restore_read = (f"{guarded}\n    {root}$rootStartTime }}", f"{root}$rootRecord.StartTime }}")
    planted_error = "planted launched root start time read error"
    root_fault = f'                throw "{planted_error}"\n'
    for guard_record in (True, False):
        case = tmp_path / str(guard_record)
        case.mkdir()
        changes = () if guard_record else (restore_read,)
        script = mutant(
            case,
            *ROOT_IDENTITY_FAILURE,
            DETACH_OUTPUT,
            (root_fault, WAIT_FOR_FIXTURE_ROOT + root_fault),
            *changes,
        )
        wrapper = case / "strict.ps1"
        wrapper.write_text(
            "param([string]$Triplet, [int]$AttemptSeconds, [int]$StopSeconds, "
            "[int]$RetryPauseSeconds)\n"
            "Set-StrictMode -Version Latest\n"
            f'& "$PSScriptRoot/{script.name}" @PSBoundParameters\n',
            encoding="utf-8",
        )
        run = run_mutant_attempt(case, wrapper, "-AttemptSeconds", "2", mode="rootonly")
        try:
            assert (run.calls, run.exports) == (1, ()), run.output
            assert len(run.roots) == 1, run.output
            pid = run.roots[0]
            if guard_record:
                assert run.returncode == 1, run.output
                assert f"could not verify identity of vcpkg process {pid}" in run.diagnostic
                assert planted_error in run.diagnostic
                assert not running(pid)
            else:
                assert "The property 'StartTime' cannot be found on this object." in run.diagnostic
                assert running(pid)
        finally:
            stop_children(run)


def test_strict_mode_walks_and_stops_a_child_tree(tmp_path: Path) -> None:
    """Strict mode must discover the child, then stop it and report vcpkg's exit code."""
    seen_guard = (
        "($Seen.ContainsKey($child.Process.Id) -and\n"
        "                        $child.StartTime -eq $Seen[$child.Process.Id].StartTime)"
    )
    seen_unguarded = "$child.StartTime -eq $Seen[$child.Process.Id].StartTime"
    generation = """    $generation = @(
        if ($IncludeExitedParents) {
            $members.Where({ $null -ne $_.StartTime })
        } else {
            Get-LiveSeeds -Table $snapshot.Table -Members $members -Unidentified $Unidentified
        }
    )"""
    generation_unwrapped = """    $generation = if ($IncludeExitedParents) {
        @($members.Where({ $null -ne $_.StartTime }))
    } else {
        @(Get-LiveSeeds -Table $snapshot.Table -Members $members -Unidentified $Unidentified)
    }"""
    for name, old, new, missing_property in (
        ("guarded", seen_guard, seen_guard, None),
        ("seen_unguarded", seen_guard, seen_unguarded, "StartTime"),
        ("generation_unwrapped", generation, generation_unwrapped, "Count"),
    ):
        case = tmp_path / name
        case.mkdir()
        script = mutant(case, old, new)
        wrapper = case / "strict.ps1"
        wrapper.write_text(
            "param([string]$Triplet, [int]$Attempts, [int]$RetryPauseSeconds)\n"
            "Set-StrictMode -Version Latest\n"
            f'& "$PSScriptRoot/{script.name}" @PSBoundParameters\n',
            encoding="utf-8",
        )
        run = run_script(case, ("failchild",), "-Attempts", "1", script=wrapper)
        try:
            if missing_property is None:
                assert run.returncode == 1, run.output
                terminal = run.diagnostic.partition("Last attempt ")[2].partition("\n")[0]
                assert "exited 7" in terminal, run.output
                assert "cannot be found on this object" not in run.diagnostic, run.output
                assert "Cleanup failed" not in run.diagnostic, run.output
                assert run.children and not any(running(pid) for pid in run.children), run.output
            else:
                defect = f"The property '{missing_property}' cannot be found on this object."
                assert defect in run.diagnostic, run.output
                assert "Cleanup failed" in run.diagnostic, run.output
        finally:
            stop_children(run)


EXIT_DURING_ROOT_READ = (
    LINUX_READ,
    "            if ($HoldHandle -and $attempt -eq 1 -and !$Process.HasExited) {\n"
    + WAIT_FOR_FIXTURE_ROOT
    + """                $Process.Kill()
                if (!$Process.WaitForExit(2000)) { throw "fixture root did not exit" }
                throw "planted root identity error after exit"
            }
"""
    + LINUX_READ,
)


def test_the_launched_root_identity_error_survives_its_exit(tmp_path: Path) -> None:
    """Applying the disappearance filter to the launched root lets the retry run."""
    for preserve_failure in (True, False):
        case = tmp_path / str(preserve_failure)
        case.mkdir()
        bypass = (
            ()
            if preserve_failure
            else (("-PreserveFailure:$HoldHandle", "-PreserveFailure:$false"),)
        )
        script = mutant(case, *EXIT_DURING_ROOT_READ, *bypass)
        run = run_mutant_attempt(case, script, mode="rootonly")
        try:
            assert (run.returncode, run.calls) == (
                (1, 1) if preserve_failure else (0, 2)
            ), run.output
            assert len(run.roots) == 1 and not running(run.roots[0]), run.output
            output = run.diagnostic
            assert (f"could not verify identity of vcpkg process {run.roots[0]}" in output) is (
                preserve_failure
            )
            assert ("planted root identity error after exit" in output) is preserve_failure
        finally:
            stop_children(run)


FIXTURE_CHILD = """            if ($null -eq $script:FixtureChildFile) {
                $script:FixtureChildFile = [IO.FileInfo]::new(
                    [IO.Path]::Combine($env:STUB_DIR, "child1"))
            }
            # The stand-in can append PIDs during a scan.
            $script:FixtureChildFile.Refresh()
            if (-not $script:FixtureChildFile.Exists) {
                $script:FixtureChildLength = $null
                $script:FixtureChildIds = $null
            } elseif ($script:FixtureChildLength -ne $script:FixtureChildFile.Length) {
                $script:FixtureChildIds = [int[]][IO.File]::ReadAllLines(
                    $script:FixtureChildFile.FullName)
                $script:FixtureChildLength = $script:FixtureChildFile.Length
            }
            $isFixtureChild = $Process.Id -in $script:FixtureChildIds
"""
IDENTITY_FAILURE = (
    LINUX_READ,
    FIXTURE_CHILD + """            if ($isFixtureChild) { throw "planted process stat read error" }
""" + LINUX_READ,
)
FORGET_UNIDENTIFIED = (
    "    Add-UnidentifiedReason -Unidentified $Unidentified -Id $Process.Id -Reason $Reason",
    "",
)


def test_a_parent_lookup_exception_withholds_retry(tmp_path: Path) -> None:
    parent_lookup = (
        LINUX_READ,
        FIXTURE_CHILD
        + '            if ($isFixtureChild) { throw "planted parent lookup error" }\n'
        + LINUX_READ,
    )
    for forget in (False, True):
        case = tmp_path / str(forget)
        case.mkdir()
        bypass = (FORGET_UNIDENTIFIED,) if forget else ()
        script = mutant(case, *parent_lookup, *bypass)
        run = run_mutant_attempt(case, script, "-AttemptSeconds", "2")
        try:
            assert (run.returncode, run.calls) == ((0, 2) if forget else (1, 1)), run.output
            assert len(run.children) == 1 and not running(run.children[0]), run.output
            if not forget:
                output = run.diagnostic
                assert f"could not verify identity of vcpkg process {run.children[0]}" in output
                assert "planted parent lookup error" in output
        finally:
            stop_children(run)


def test_unidentified_member_prevents_retry(tmp_path: Path) -> None:
    for fail_closed in (True, False):
        case = tmp_path / str(fail_closed)
        case.mkdir()
        bypass = () if fail_closed else (FORGET_UNIDENTIFIED,)
        script = mutant(case, *IDENTITY_FAILURE, *bypass)
        run = run_mutant_attempt(case, script, "-AttemptSeconds", "2")
        try:
            assert len(run.children) == 1, run.output
            assert not running(run.children[0])
            assert (run.returncode, run.calls) == ((1, 1) if fail_closed else (0, 2)), run.output
            if fail_closed:
                output = run.diagnostic
                assert f"could not verify identity of vcpkg process {run.children[0]}" in output
                assert "planted process stat read error" in output
        finally:
            stop_children(run)


REAP_BEFORE_START_TIME_READ = (
    LINUX_READ,
    FIXTURE_CHILD + """            if ($isFixtureChild -and !$script:ReapedTestPid) {
                $script:ReapedTestPid = $Process.Id
                $Process.Kill()
                if (-not $Process.WaitForExit(1000)) { throw "fixture child did not exit" }
                throw "planted start time read after exit"
            }
""" + LINUX_READ,
)
STALE_EXIT_STATUS = (
    "        if ($Process.get_HasExited()) {",
    "        if ($Process.Id -ne $script:ReapedTestPid -and $Process.get_HasExited()) {",
)
SKIP_ABSENCE_CHECK = (
    "        if ($null -eq $current -or $current.get_HasExited()) {",
    "        if ($false) {",
)


def test_absent_member_with_stale_exit_status_does_not_prevent_retry(tmp_path: Path) -> None:
    for check_absence in (True, False):
        case = tmp_path / str(check_absence)
        case.mkdir()
        bypass = () if check_absence else (SKIP_ABSENCE_CHECK,)
        script = mutant(case, *REAP_BEFORE_START_TIME_READ, STALE_EXIT_STATUS, *bypass)
        run = run_mutant_attempt(case, script, "-AttemptSeconds", "2", mode="hang3")
        try:
            assert (len(run.roots), len(run.children)) == (1, 3), run.output
            assert not any(running(pid) for pid in (*run.roots, *run.children))
            assert (run.returncode, run.calls) == ((0, 2) if check_absence else (1, 1)), run.output
            if not check_absence:
                assert "planted start time read after exit" in run.diagnostic
        finally:
            stop_children(run)


def test_clean_exit_rechecks_only_missing_child_pids(tmp_path: Path) -> None:
    """An earlier access denial is harmless only after the child is confirmed gone."""
    for kind in (
        "gone",
        "late",
        "overrun",
        "live",
        "root",
        "unreadable",
        "mixed",
        "limit",
        "overflow",
    ):
        case = tmp_path / kind
        case.mkdir()
        check_candidate_exit(case, kind)


def check_candidate_exit(tmp_path: Path, kind: str) -> None:
    """Inject unresolved process records after one successful stand-in install."""
    anchor = "        $preStatus = Read-ExitStatus -Process $process"
    lookup_anchor = "function Find-ProcessById {\n    param([int]$Id)\n"
    plant = """
        Add-UnidentifiedReason -Unidentified $unidentified -Id TARGET -Reason 'planted denied handle'
"""
    lookup = {
        "live": "return (Get-Process -Id $PID)",
        # Still listed at the first two checks, gone at the third.
        "late": "if (++$script:lookups -le 2) { return (Get-Process -Id $PID) }; return",
        # Gone, but only seen so after the 4 s stop budget.
        "overrun": "Start-Sleep -Milliseconds 4100; return",
        "unreadable": "throw 'planted lookup failure'",
    }.get(kind, "return")
    target = "$process.Id" if kind == "root" else "2147483647"
    plant = plant.replace("TARGET", target)
    fake_id = "$Id -eq 2147483647"
    if kind == "mixed":
        plant += "        Add-UnidentifiedReason -Unidentified $unidentified -Id $PID -Reason 'still live'\n"
    if kind in ("limit", "overflow"):
        count = 64 if kind == "limit" else 65
        fake_id = "$Id -ge 2147483500"
        plant += f"""
        foreach ($number in 2..{count}) {{
            Add-UnidentifiedReason -Unidentified $unidentified -Id (2147483647 - $number) -Reason 'gone'
        }}
"""
    # Keep the real lookup and its absent-PID handling for the installer and tracked children.
    injected = f"    if ({fake_id}) {{ {lookup} }}\n"
    script = mutant(tmp_path, anchor, plant + anchor, (lookup_anchor, lookup_anchor + injected))
    work = tmp_path / "work"
    work.mkdir()
    run = run_script(work, ("ok", "ok"), "-StopSeconds", "4", script=script)
    assert run.calls == 1, run.output
    if kind in ("gone", "late", "limit"):
        assert run.returncode == 0 and run.exports, run.output
    else:
        assert run.returncode != 0 and not run.exports, run.output
        assert "planted denied handle" in run.diagnostic


MISSING_CHILDREN = "    if (-not $IsWindows) {\n        return\n    }\n    $timeout = Get-StopScan"
# A Linux start time is a tick count, the Windows process table has dates.
MISSING_ROOT = (
    "@(Get-MissingParentChildren -Root $Root ",
    "@(Get-MissingParentChildren -Root @{ Process = $Root.Process; StartTime = $script:started } ",
)
ORPHAN_ROWS = """$script:tableReads = 0
$script:started = Get-Date
function Get-CimInstance {
    param($ClassName, $Property, $OperationTimeoutSec, $ErrorAction)
    $script:tableReads++
    PLAN
}
function New-Row {
    param([int]$Id, [int]$ParentId, [double]$Age)
    [pscustomobject]@{ ProcessId = $Id; ParentProcessId = $ParentId
        CreationDate = $script:started.AddSeconds($Age) }
}
"""


def test_a_child_left_by_a_vanished_candidate_is_waited_for(tmp_path: Path) -> None:
    """The walk never saw below an unidentified child, so its own children count too."""
    left = "New-Row -Id 4242 -ParentId 2147483647 -Age 1"
    cases = {
        # (process table, step passes)
        "leaves": (f"if ($script:tableReads -le 2) {{ {left} }}", True),
        "stays": (left, False),
        "older": ("New-Row -Id 4242 -ParentId 2147483647 -Age -60", True),
        "unrelated": ("New-Row -Id 4242 -ParentId 4241 -Age 1", True),
        "unreadable": ("throw 'planted table failure'", False),
        # Without the look below the candidate, the process that stays is accepted.
        "blind": (left, True),
    }
    anchor = "        $preStatus = Read-ExitStatus -Process $process"
    plant = """
        Add-UnidentifiedReason -Unidentified $unidentified -Id 2147483647 -Reason 'planted denied handle'
"""
    for name, (rows, passes) in cases.items():
        case = tmp_path / name
        work = case / "work"
        work.mkdir(parents=True)
        platform = (
            ()
            if name == "blind"
            else ((MISSING_CHILDREN, MISSING_CHILDREN.replace("-not $IsWindows", "$false")),)
        )
        script = mutant(
            case,
            anchor,
            plant + anchor,
            (ATTEMPT_LOOP, ORPHAN_ROWS.replace("PLAN", rows) + ATTEMPT_LOOP),
            MISSING_ROOT,
            *platform,
        )
        run = run_script(work, ("ok",), "-StopSeconds", "4", script=script)
        assert run.calls == 1, run.output
        assert (run.returncode == 0) == passes, (name, run.output)
        if name == "stays":
            assert "its child process 4242 still ran" in run.diagnostic
        if name == "unreadable":
            assert "planted table failure" in run.diagnostic


def test_missing_candidate_does_not_leave_a_tracked_child_running(tmp_path: Path) -> None:
    """A missing PID allows handoff only after every tracked child is stopped."""
    anchor = "        $preStatus = Read-ExitStatus -Process $process"
    plant = """
        Add-UnidentifiedReason -Unidentified $unidentified -Id 2147483647 -Reason 'missing candidate'
"""
    script = mutant(tmp_path, anchor, plant + anchor)
    work = tmp_path / "work"
    work.mkdir()
    run = run_script(work, ("okchild",), script=script)
    try:
        assert len(run.children) == 1, run.output
        assert not running(run.children[0]), run.output
        assert run.returncode == 0 and run.exports, run.output
        assert run.calls == 1
    finally:
        stop_children(run)


def test_missing_candidate_does_not_hide_a_failed_child_stop(tmp_path: Path) -> None:
    """A stop error of a tracked child still fails a clean exit with a missing PID."""
    anchor = "        $preStatus = Read-ExitStatus -Process $process"
    plant = """
        Add-UnidentifiedReason -Unidentified $unidentified -Id 2147483647 -Reason 'missing candidate'
"""
    kill = "            $member.Kill($true)\n"
    script = mutant(
        tmp_path, anchor, plant + anchor, (kill, "            throw 'planted stop failure'\n")
    )
    work = tmp_path / "work"
    work.mkdir()
    run = run_script(work, ("okchild",), "-StopSeconds", "4", script=script)
    try:
        assert run.returncode != 0 and not run.exports, run.output
        assert "planted stop failure" in run.diagnostic
    finally:
        stop_children(run)


def test_final_scan_candidate_may_vanish_after_a_clean_exit(tmp_path: Path) -> None:
    """A child first seen, and denied, by the final scan is waited for as well."""
    plant = """        if ($Phase -eq "final") {
            Add-UnidentifiedReason -Unidentified $Unidentified -Id 2147483647 -Reason 'denied in scan'
        }
"""
    guard = (
        "            if (-not $IsWindows -and $seen.Count -eq 0 -and $unidentified.Count -eq 0) {"
    )
    script = mutant(
        tmp_path,
        STOP_SCAN,
        plant + STOP_SCAN,
        # Take the Windows path, which always scans after a clean exit.
        (guard, guard.replace("-not $IsWindows", "$false")),
    )
    work = tmp_path / "work"
    work.mkdir()
    run = run_script(work, ("ok",), script=script)
    assert run.returncode == 0 and run.exports, run.output
    assert "Final process scan after vcpkg exit 0" in run.output
    assert run.calls == 1


def test_missing_candidate_does_not_forgive_a_failed_install(tmp_path: Path) -> None:
    """A vanished PID clears nothing when vcpkg itself exited nonzero."""
    anchor = "        $preStatus = Read-ExitStatus -Process $process"
    plant = """
        Add-UnidentifiedReason -Unidentified $unidentified -Id 2147483647 -Reason 'missing candidate'
"""
    script = mutant(tmp_path, anchor, plant + anchor)
    work = tmp_path / "work"
    work.mkdir()
    run = run_script(work, ("fail", "ok"), script=script)
    assert run.returncode != 0 and not run.exports, run.output
    assert run.calls == 1
    assert "missing candidate" in run.diagnostic


def test_success_does_not_leave_a_tracked_child_alive(tmp_path: Path) -> None:
    """No missing PID is needed to require settlement of an observed child."""
    run = run_script(tmp_path, ("okchild",))
    try:
        assert len(run.children) == 1, run.output
        assert not running(run.children[0]), run.output
        assert run.returncode == 0 and run.exports, run.output
        assert run.calls == 1
    finally:
        stop_children(run)


def test_missing_candidate_still_requires_final_scan(tmp_path: Path) -> None:
    """A missing PID cannot hide a late process discovery failure."""
    anchor = "        $preStatus = Read-ExitStatus -Process $process"
    plant = """
        Add-UnidentifiedReason -Unidentified $unidentified -Id 2147483647 -Reason 'missing candidate'
"""
    script = mutant(
        tmp_path,
        anchor,
        plant + anchor,
        (
            STOP_SCAN,
            '        if ($Phase -eq "final") { throw "planted final scan failure" }\n' + STOP_SCAN,
        ),
    )
    work = tmp_path / "work"
    work.mkdir()
    run = run_script(work, ("ok",), script=script)
    assert run.returncode != 0 and not run.exports, run.output
    assert "final process table read failed: planted final scan failure" in run.diagnostic


def _isolated_git_env() -> dict[str, str]:
    """Build a Git subprocess environment isolated from caller, global, and system configs."""
    return {
        **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
    }


def _write_port_manifest(
    vcpkg_root: Path, port: str, payload: Mapping[str, object] | str | None
) -> None:
    """Write or omit one vcpkg port manifest under ports/<port>/vcpkg.json."""
    if payload is None:
        return
    port_dir = vcpkg_root / "ports" / port
    port_dir.mkdir(parents=True, exist_ok=True)
    raw = payload if isinstance(payload, str) else json.dumps(payload)
    (port_dir / "vcpkg.json").write_text(raw, encoding="utf-8")


def init_vcpkg_repo(
    vcpkg_root: Path,
    zimg_manifest: Mapping[str, object] | str | None,
    pkgconf_manifest: Mapping[str, object] | str | None,
    *,
    extra_commit: bool = False,
) -> str:
    """Create an isolated vcpkg Git repository with port manifests and return HEAD."""
    env = _isolated_git_env()
    vcpkg_root.mkdir(parents=True, exist_ok=True)
    _write_port_manifest(vcpkg_root, "zimg", zimg_manifest)
    _write_port_manifest(vcpkg_root, "pkgconf", pkgconf_manifest)
    (vcpkg_root / "README").write_text("vcpkg fixture\n", encoding="utf-8")
    for git_args in (
        ("init", "-q"),
        ("add", "-A"),
        ("commit", "-q", "-m", "init"),
    ):
        run_command(
            [GIT, "-C", str(vcpkg_root), *git_args],
            allowed_executables=(GIT,),
            env=env,
            capture_output=True,
            text=True,
            check=True,
            timeout_seconds=30,
        )
    if extra_commit:
        (vcpkg_root / "README").write_text("vcpkg fixture v2\n", encoding="utf-8")
        run_command(
            [GIT, "-C", str(vcpkg_root), "commit", "-qam", "second"],
            allowed_executables=(GIT,),
            env=env,
            capture_output=True,
            text=True,
            check=True,
            timeout_seconds=30,
        )
    head = run_command(
        [GIT, "-C", str(vcpkg_root), "rev-parse", "HEAD"],
        allowed_executables=(GIT,),
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout_seconds=30,
    ).stdout
    return str(head).strip()


def test_cache_root_creates_folders_and_sets_exact_vcpkg_cache_variables(
    tmp_path: Path,
) -> None:
    """With -CacheRoot, both directories exist, file counts print, and vcpkg receives exact sources."""
    empty_case = tmp_path / "empty"
    empty_case.mkdir()
    cache_root = tmp_path / "vcpkg-cache"
    expected_binary = f"clear;files,{cache_root / 'binary'},readwrite"
    expected_assets = f"clear;x-azurl,file://{(cache_root / 'assets').as_posix()}/,,readwrite"
    run = run_script(empty_case, ("ok",), "-CacheRoot", str(cache_root))
    assert (run.returncode, run.calls) == (0, 1), run.output
    assert (cache_root / "binary").is_dir()
    assert (cache_root / "assets").is_dir()
    assert run.binary_sources == (expected_binary,)
    assert run.asset_sources == (expected_assets,)
    assert "x-block-origin" not in (run.asset_sources[0] or "")
    assert "x-gha" not in (run.binary_sources[0] or "")
    assert f"vcpkg cache at {cache_root}: 0 binary file(s), 0 asset file(s)" in run.output
    assert all(
        not line.startswith(("VCPKG_BINARY_SOURCES=", "X_VCPKG_ASSET_SOURCES="))
        for line in run.exports
    )

    seeded_case = tmp_path / "seeded"
    seeded_case.mkdir()
    (cache_root / "binary" / "ab").mkdir(parents=True, exist_ok=True)
    (cache_root / "binary" / "ab" / "pkg.zip").write_bytes(b"z")
    (cache_root / "assets" / "sha512-a").write_bytes(b"a")
    (cache_root / "assets" / "sha512-b").write_bytes(b"b")
    seeded = run_script(seeded_case, ("ok",), "-CacheRoot", str(cache_root))
    assert (seeded.returncode, seeded.calls) == (0, 1), seeded.output
    assert f"vcpkg cache at {cache_root}: 1 binary file(s), 2 asset file(s)" in seeded.output


def test_without_cache_root_neither_vcpkg_cache_variable_is_set(tmp_path: Path) -> None:
    """Without -CacheRoot, the script sets neither VCPKG_BINARY_SOURCES nor X_VCPKG_ASSET_SOURCES."""
    guard = "if ($PSBoundParameters.ContainsKey('CacheRoot')) {\n    Initialize-VcpkgCache -RootPath $CacheRoot\n}"
    unconditional = f"Initialize-VcpkgCache -RootPath '{tmp_path / 'forced'}'"
    for force_cache in (False, True):
        case = tmp_path / str(force_cache)
        case.mkdir()
        script = mutant(case, guard, unconditional) if force_cache else SCRIPT
        run = run_script(case, ("ok",), script=script)
        assert (run.returncode, run.calls) == (0, 1), run.output
        if force_cache:
            assert run.binary_sources != (None,)
            assert run.asset_sources != (None,)
        else:
            assert run.binary_sources == (None,)
            assert run.asset_sources == (None,)
            assert "vcpkg cache at " not in run.output


def test_print_cache_key_formats_commit_triplet_and_port_versions(tmp_path: Path) -> None:
    """-PrintCacheKey combines triplet, vcpkg HEAD, and port versions including port-version."""
    base_case = tmp_path / "base"
    base_case.mkdir()
    commit = init_vcpkg_repo(
        base_case / "vcpkg",
        {"name": "zimg", "version": "3.0.6"},
        {"name": "pkgconf", "version-semver": "2.4.3", "port-version": 2},
    )
    base = run_script(base_case, (), "-PrintCacheKey")
    assert (base.returncode, base.calls, base.exports) == (0, 0, ()), base.output
    assert base.output.strip() == f"vmaf-zimg-vcpkg-v1-{TRIPLET}-{commit}-3.0.6-2.4.3-2"


def test_print_cache_key_changes_with_triplet_commit_and_port_versions(tmp_path: Path) -> None:
    """Changing triplet, vcpkg commit, or either port version produces a distinct cache key."""
    base_case = tmp_path / "base"
    base_case.mkdir()
    commit = init_vcpkg_repo(
        base_case / "vcpkg",
        {"name": "zimg", "version": "3.0.6"},
        {"name": "pkgconf", "version-semver": "2.4.3", "port-version": 2},
    )
    base_key = run_script(base_case, (), "-PrintCacheKey").output.strip()

    alt_triplet_case = tmp_path / "triplet"
    alt_triplet_case.mkdir()
    alt_triplet = run_script(
        alt_triplet_case,
        (),
        "-PrintCacheKey",
        triplet="arm64-windows-static-md",
        vcpkg_root=base_case / "vcpkg",
    )
    assert alt_triplet.returncode == 0, alt_triplet.output
    assert alt_triplet.output.strip() != base_key
    assert "arm64-windows-static-md" in alt_triplet.output.strip()

    new_commit_case = tmp_path / "commit"
    new_commit_case.mkdir()
    commit2 = init_vcpkg_repo(
        new_commit_case / "vcpkg",
        {"name": "zimg", "version": "3.0.6"},
        {"name": "pkgconf", "version-semver": "2.4.3", "port-version": 2},
        extra_commit=True,
    )
    assert commit2 != commit
    moved_commit = run_script(new_commit_case, (), "-PrintCacheKey")
    assert moved_commit.returncode == 0, moved_commit.output
    assert moved_commit.output.strip() != base_key

    for slug, zimg_manifest, pkgconf_manifest, expected_tail in (
        (
            "zimg-ver",
            {"name": "zimg", "version-date": "2026-12-01"},
            {"name": "pkgconf", "version-semver": "2.4.3", "port-version": 2},
            "-2026-12-01-2.4.3-2",
        ),
        (
            "pkgconf-ver",
            {"name": "zimg", "version": "3.0.6#1"},
            {"name": "pkgconf", "version-string": "2.5.0"},
            "-3.0.6-1-2.5.0",
        ),
    ):
        case = tmp_path / slug
        case.mkdir()
        init_vcpkg_repo(case / "vcpkg", zimg_manifest, pkgconf_manifest)
        moved = run_script(case, (), "-PrintCacheKey")
        assert moved.returncode == 0, moved.output
        assert moved.output.strip().endswith(expected_tail)
        assert moved.output.strip() != base_key


def test_print_cache_key_exits_nonzero_on_missing_or_unreadable_manifest(
    tmp_path: Path,
) -> None:
    """-PrintCacheKey fails closed when vcpkg.json is missing or holds an unreadable version."""
    cases: tuple[tuple[str, dict[str, object] | str | None, dict[str, object] | None, str], ...] = (
        ("missing-zimg", None, {"name": "pkgconf", "version": "2.4.3"}, "missing vcpkg port"),
        ("missing-pkgconf", {"name": "zimg", "version": "3.0.6"}, None, "missing vcpkg port"),
        (
            "no-version",
            {"name": "zimg"},
            {"name": "pkgconf", "version": "2.4.3"},
            "missing version",
        ),
        (
            "empty-ver",
            {"name": "zimg", "version": "  "},
            {"name": "pkgconf", "version": "2.4.3"},
            "unreadable version",
        ),
        ("bad-json", "{unclosed", {"name": "pkgconf", "version": "2.4.3"}, "Conversion from JSON"),
        (
            "bad-port-ver",
            {"name": "zimg", "version": "3.0.6", "port-version": ""},
            {"name": "pkgconf", "version": "2.4.3"},
            "unreadable port-version",
        ),
    )
    for name, zimg_manifest, pkgconf_manifest, expected_error in cases:
        case = tmp_path / name
        case.mkdir()
        init_vcpkg_repo(case / "vcpkg", zimg_manifest, pkgconf_manifest)
        run = run_script(case, (), "-PrintCacheKey")
        assert (run.calls, run.exports) == (0, ()), (name, run.output)
        assert run.returncode != 0, (name, run.output)
        assert expected_error in run.diagnostic, (name, run.diagnostic)
        assert not run.output.strip().startswith("vmaf-zimg-vcpkg-v1-"), (name, run.output)


def test_print_cache_key_exits_nonzero_on_git_failure(tmp_path: Path) -> None:
    """-PrintCacheKey exits non-zero when VCPKG_INSTALLATION_ROOT is not a Git repository."""
    git_fail = tmp_path / "no-git"
    git_fail.mkdir()
    _write_port_manifest(git_fail / "vcpkg", "zimg", {"name": "zimg", "version": "3.0.6"})
    _write_port_manifest(git_fail / "vcpkg", "pkgconf", {"name": "pkgconf", "version": "2.4.3"})
    no_git_run = run_script(git_fail, (), "-PrintCacheKey")
    assert (no_git_run.calls, no_git_run.exports) == (0, ()), no_git_run.output
    assert no_git_run.returncode != 0, no_git_run.output
    assert "git rev-parse HEAD failed" in no_git_run.diagnostic, no_git_run.diagnostic


def test_vcpkg_always_failing_with_cache_root_still_exits_nonzero_after_all_attempts(
    tmp_path: Path,
) -> None:
    """A persistent failure with -CacheRoot runs all bounded attempts and fails the step."""
    cache_root = tmp_path / "vcpkg-cache"
    run = run_script(
        tmp_path,
        ("fail", "fail", "fail", "fail", "ok"),
        "-CacheRoot",
        str(cache_root),
    )
    assert (run.calls, run.exports) == (4, ()), run.output
    assert run.returncode != 0
    assert f"vcpkg install failed for {TRIPLET} after 4 attempt(s)" in run.output
    expected_binary = f"clear;files,{cache_root / 'binary'},readwrite"
    expected_assets = f"clear;x-azurl,file://{(cache_root / 'assets').as_posix()}/,,readwrite"
    assert run.binary_sources == (expected_binary,) * 4
    assert run.asset_sources == (expected_assets,) * 4
