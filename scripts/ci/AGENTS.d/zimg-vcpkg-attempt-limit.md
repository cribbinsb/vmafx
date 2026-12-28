---
paths:
  - .github/actions/zimg-windows/action.yml
  - scripts/ci/tests/test_master_concurrency_contract.py
  - scripts/ci/setup-zimg-windows.ps1
  - scripts/ci/tests/test_setup_zimg_windows.py
  - scripts/ci/tests/test_zimg_in_ci_jobs.py
  - scripts/ci/tests/test_ci_impact.py
  - docs/development/ci.md
invariant: vcpkg attempt bounded; kill errors final; settle on exit on Windows; CI action caches binary+assets, bundle uncached.
area: gates
---
# Windows zimg vcpkg attempt limit

Script: `setup-zimg-windows.ps1`. Hang record: job 143457007517 (2026-12-02),
`Downloading msys2-coreutils-8.32-5` until 120-minute job limit. Full text:
`docs/development/ci.md`, "vcpkg install of zimg on Windows (2026-12-02)".

- Launch: `Start-Process -PassThru`. Windows captures handle before resume.
  Linux launch object's wait state tracks own child. Failed root start-time
  read -> kill and wait via launch object, keep identity error, no retry.
- Timed wait only: `Wait-Attempt` waits `WaitForExit` at most
  `$PollMilliseconds` (2000) per pass, `Stopwatch` budget, pass count bounded.
  Bare `WaitForExit()` = hang until job limit.
- Poll: wait up to 2 s between reads, plus scan time. Seed from live matching
  identities. Reject children older than claimed parent. Retain observations,
  including orphans.
- Windows: shortlist from `Win32_Process`. Row `CreationDate` older than
  claimed parent -> skip before handle open, log once. Reason, inferred: boot
  process keeps dead parent PID, vcpkg child gets that PID, handle denied
  forever (job 158614342608: PIDs 728, 848; log has no names). No
  `CreationDate` -> keep candidate.
- Hold handle of each remaining candidate first.
  `NtQueryInformationProcess` through handle -> parent ID. Creation time from
  held process. Handle blocks PID reuse.
- Linux: one `/proc/<pid>/stat` record -> PPID (4), start tick (22).
  Parse after last `)`. Use start tick at seed, walk and stop.
- Bounds: `-AttemptSeconds` 1..3600 (default 900 = 1.66 x slowest healthy
  install, 541 s); `-Attempts` 1..5 (default 4, first included);
  `-RetryPauseSeconds` 0..300 (default 30, x3 per retry);
  `-StopSeconds` 1..600 (default 60).
- Retry (`Get-RetryPause`): hung first attempt -> one retry, no pause; hung
  later attempt -> no retry. Error exit -> pause 30, 90, 270 s; retry 2+ only
  if started within `-AttemptSeconds` + `-StopSeconds`. Worst case stays two
  hung attempts. Reason: 503 outage failed two instant attempts (run
  51758540137, 2026-12-25).
- Stop order: final read, fresh identity check before held descendant kill.
  Same path after timeout, nonzero exit and failed poll.
- Post-kill: up to 64 scans. Windows children retain PPID after parent exit.
  Held handles anchor early scans and scans after all held handles signal.
  Kill and wait for new members, repeat until post-exit scan finds none.
- One monotonic `-StopSeconds` allowance for cleanup scans, additional kills
  and waits. Windows CIM timeout: whole seconds left, clamped to 1..5 s.
  Any scan returned at or after deadline -> fail.
- Clean exit, unidentified IDs (max 64, never root): judge after cleanup, not
  at vcpkg exit. Re-look every 200 ms within `-StopSeconds`. All gone and no
  stop error -> clear. Reason: exiting child denies handle, stays listed
  (job 158544291070, 2026-12-23). Nonzero exit clears nothing.
  Walk never went below such ID -> also wait for table rows naming it as
  parent, created after vcpkg (`Get-MissingParentChildren`).
- Failed final read -> stop known members. Kill error, scan error,
  unidentified process or surviving PID -> fail without retry. Include PID
  and message for each kill error, last reason and exit code if available.
- `Kill()` without `$true` forbidden: misses processes started since last read.
- Residual: descendant can escape if it starts and loses an unobserved
  parent between scans. Escaped process in log -> Windows job object.
- Linux tree kill: best-effort `SIGSTOP`, list children, `SIGKILL`, recurse
  through listed children. Signal may return before parent stops. Residual:
  child born after listing can escape if reparented before rescan. Old PPID
  lost. Rescan can find late children of live members.
- Linux signal to non-child PID after recheck -> reuse window. `pidfd_open` and
  `pidfd_send_signal` need native interop compiled by `Add-Type`. Windows
  production path already blocks PID reuse with held handles.
- Stop errors: `Win32Exception`, `AggregateException`, any other error ->
  fatal even after target exit. Aggregate can include unseen targets.
- Race: vcpkg exit between timed wait and stop possible. Kill on exited process
  returns, no throw. After stop read `ExitCode`: 0 -> install complete, break;
  stopped process reports nonzero (-1 Windows `TerminateProcess`, 137 Linux).
- No step `timeout-minutes`: step limit stops without retry and counts against
  job limit (ADR-3367). Defaults change -> recheck job-limit table in `ci.md`.
- Cache (`zimg-windows`): `-CacheRoot` binary+assets, `-PrintCacheKey`, no
  `x-block-origin`; tester bundle uncached.
- Tests: `scripts/ci/tests/test_setup_zimg_windows.py`, pwsh + bash stand-in
  vcpkg (`hang` / `hang3` / `orphan` / `fail` / `failchild` / `ok` per call;
  wrong arguments exit 8; process of earlier call still running exit 10).
  Mutants pinned: untimed wait, poll dropped, one wait per member, kill of
  vcpkg alone (step fails naming children; retry meets live child). Stop
  skipped after failed attempt, stop error leaving child running, exit-code
  check dropped, `pkgconf` without triplet. PID-only ancestry, missing pre-kill
  identity check, split candidate read, lost parent lookup error, skipped
  early or post-exit scan. Kill error demoted to warning, acceptance after
  scan deadline, missing start time blocking root cleanup, version status
  ignored, read error aborting cleanup, missing terminal reason.
  Bounds checked, including `-AttemptSeconds 1`. Stand-in needs Linux
  `/proc/<pid>/stat`. Missing `pwsh` on Linux Actions -> fail. Other OS -> skip.
