# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
#
# Install zimg and a working pkg-config on a Windows CI runner, and export both
# to the steps that follow (ADR-3396).
#
# The default build needs zimg, and Meson finds it through pkg-config. The only
# pkg-config on a hosted runner is Strawberry Perl's, which Meson refuses as
# broken, so the job installs pkgconf from vcpkg and names it in PKG_CONFIG.
#
# The triplet must match the C runtime of the build, because a static zimg
# carries that runtime into the link: `x64-windows-static-md` for /MD, which is
# what a release buildtype selects, and `x64-windows-static` for -Db_vscrt=mt.
#
# zimg's pkg-config file names libstdc++ as a private library by default, and a
# static link reads it: `link` then stops at LNK1181 on stdc++.lib. MSVC has no
# such library and its own C++ runtime links on its own, so the name is removed.
#
# Usage:
#   pwsh -File scripts/ci/setup-zimg-windows.ps1 -Triplet <vcpkg triplet> [-CacheRoot <dir>]
#   pwsh -File scripts/ci/setup-zimg-windows.ps1 -Triplet <vcpkg triplet> -PrintCacheKey

[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$Triplet,

    # Optional directory holding `binary` (VCPKG_BINARY_SOURCES) and `assets`
    # (X_VCPKG_ASSET_SOURCES) caches for this vcpkg run.
    [string]$CacheRoot,

    # Print the immutable vcpkg cache key for this triplet and vcpkg tree, then exit.
    [switch]$PrintCacheKey,

    # One vcpkg install attempt may run this long; then it and every process it
    # started are stopped. The slowest healthy install measured took 541 s (31
    # Windows jobs, 2026-12-02), so 900 s keeps a margin of 1.66.
    [ValidateRange(1, 3600)]
    [int]$AttemptSeconds = 900,

    # Attempts in all, the first one included. An attempt that ran past its limit
    # is tried again only if it was the first; see Get-RetryPause.
    [ValidateRange(1, 5)]
    [int]$Attempts = 4,

    # Pause before the retry of an attempt that exited with an error. Each further
    # pause is three times as long: 30, 90 and 270 s. A download server that
    # answers 503 needs minutes, not seconds, to come back (workflow run
    # 51758540137, 2026-12-25: two attempts failed within seconds).
    [ValidateRange(0, 300)]
    [int]$RetryPauseSeconds = 30,

    # After a stop, vcpkg and every process it started have this long to exit;
    # one still running then fails the step, so no attempt runs next to it.
    [ValidateRange(1, 600)]
    [int]$StopSeconds = 60
)

$ErrorActionPreference = 'Stop'

# Maximum wait between process-table reads, excluding the time spent reading.
$PollMilliseconds = 2000

# Wait between checks that an unidentified child has left the process table.
$GonePollMilliseconds = 200

# Process IDs already named in the log as older than their supposed parent.
$OlderReported = @{}

# Get-Process distinguishes an absent PID from other lookup errors.
function Find-ProcessById {
    param([int]$Id)
    try {
        Get-Process -Id $Id -ErrorAction Stop
    }
    catch {
        if ($_.FullyQualifiedErrorId -notlike 'NoProcessFoundForGivenId,*') {
            throw
        }
    }
}

function Read-LinuxProcessRecord {
    param([int]$Id)
    $stat = [IO.File]::ReadAllText("/proc/$Id/stat")
    # comm can contain spaces and parentheses. The suffix starts at field 3.
    $end = $stat.LastIndexOf([char]41)
    $fields = $stat.Substring($end + 1).Trim() -split "\s+"
    if ($end -lt 0 -or $fields.Count -lt 20) {
        throw "invalid process stat record for $Id"
    }
    $startTick = [uint64]$fields[19]
    @{ ParentId = [int]$fields[1]; StartTime = $startTick; Exited = $fields[0] -in "Z", "X" }
}

if ($IsWindows) {
    # Use the PID query behind PowerShell Parent, before its lookup can hide errors.
    $parentQuery = [Microsoft.PowerShell.ProcessCodeMethods].GetMethod(
        "GetParentPid", [Reflection.BindingFlags]"NonPublic, Static")
}

function Read-ExitStatus {
    param([System.Diagnostics.Process]$Process)
    try {
        $hasExited = $Process.get_HasExited()
        $exitCode = if ($hasExited) { $Process.get_ExitCode() }
        @{ Exited = $hasExited; ExitCode = $exitCode; Error = $null }
    }
    catch {
        @{ Exited = $null; ExitCode = $null; Error = $_.Exception.Message }
    }
}

function Add-UnidentifiedReason {
    param([hashtable]$Unidentified, [int]$Id, [string]$Reason)
    if (-not $Unidentified.ContainsKey($Id)) {
        $Unidentified[$Id] = @{ Reasons = [System.Collections.Generic.List[string]]::new(); More = 0 }
    }
    $failure = $Unidentified[$Id]
    if ($failure.Reasons.Contains($Reason)) {
        return
    }
    if ($failure.Reasons.Count -lt 4) {
        $failure.Reasons.Add($Reason)
    } else {
        $failure.More++
    }
}

function Register-ProcessReadFailure {
    param([System.Diagnostics.Process]$Process, [hashtable]$Unidentified, [string]$Reason,
        [switch]$PreserveFailure)
    if (-not $PreserveFailure) {
        try {
            if ($Process.get_HasExited()) {
                return
            }
            $current = Find-ProcessById -Id $Process.Id
            if ($null -eq $current -or $current.get_HasExited()) {
                return
            }
        }
        catch {
            $Reason += " | process lookup failed: $($_.Exception.Message)"
        }
    }
    Add-UnidentifiedReason -Unidentified $Unidentified -Id $Process.Id -Reason $Reason
}

function Read-ProcessRecord {
    param([System.Diagnostics.Process]$Process, [hashtable]$Unidentified,
        [switch]$HoldHandle, [switch]$IncludeParent)
    try {
        if (-not $IsWindows) {
            return Read-LinuxProcessRecord -Id $Process.Id
        }
        if ($HoldHandle -or $IncludeParent) {
            # Hold the Windows process before reading either part of its identity.
            $null = $Process.get_Handle()
        }
        $parentId = 0
        if ($IncludeParent) {
            # NtQueryInformationProcess reads the inherited PID through that handle.
            $parentId = $parentQuery.Invoke($null, @($Process))
            if ($parentId -eq -1) {
                throw "NtQueryInformationProcess failed for $($Process.Id)"
            }
        }
        @{ ParentId = $parentId; StartTime = $Process.get_StartTime(); Exited = $Process.get_HasExited() }
    }
    catch {
        $reason = $_.Exception.Message
        if ($IsWindows -and -not $HoldHandle) {
            $reason = "$($Process.ProcessName): $reason"
        }
        if (-not $IsWindows -and $HoldHandle) {
            foreach ($cause in @($_.Exception, $_.Exception.InnerException)) {
                # Reading an opened stat file of an ended process fails with ESRCH (3).
                if ($cause -isnot [IO.DirectoryNotFoundException] -and
                    $cause -isnot [IO.FileNotFoundException] -and
                    -not ($cause -is [IO.IOException] -and $cause.HResult -eq 3)) {
                    continue
                }
                $status = Read-ExitStatus -Process $Process
                if ($status.Exited -eq $true) {
                    # A reaped root has no stat record and cannot seed the Linux walk.
                    return
                }
                if ($null -ne $status.Error) {
                    $reason += " | could not read vcpkg exit status: $($status.Error)"
                }
                break
            }
        }
        Register-ProcessReadFailure -Process $Process -Unidentified $Unidentified -Reason $reason -PreserveFailure:$HoldHandle
    }
}

function Add-AncestryCandidate {
    param([hashtable]$ByParent, [int]$ParentId, [object]$Candidate)
    if ($ParentId -le 0) {
        return
    }
    if (-not $ByParent.ContainsKey($ParentId)) {
        $ByParent[$ParentId] = [System.Collections.Generic.List[object]]::new()
    }
    $ByParent[$ParentId].Add($Candidate)
}

function Get-StopScanTimeout {
    param([int]$Seconds, [System.Diagnostics.Stopwatch]$Clock)
    if ($null -eq $Clock) {
        return 5
    }
    $left = $Seconds * 1000 - $Clock.ElapsedMilliseconds
    # Get-CimInstance uses the server's default timeout for 0. Use 1 for
    # less than one second remaining and check the deadline after the scan.
    [int][Math]::Max(1, [Math]::Min(5, [Math]::Floor($left / 1000)))
}

function Read-ProcessAncestry {
    param([hashtable]$Unidentified, [int]$Seconds, [System.Diagnostics.Stopwatch]$Clock)
    $table = @{}
    $byParent = @{}
    $created = @{}
    foreach ($candidate in Get-Process -ErrorAction Stop) {
        if ($IsWindows) {
            $table[$candidate.Id] = $candidate
            continue
        }
        $record = Read-ProcessRecord -Process $candidate -Unidentified $Unidentified
        if ($null -eq $record -or $record.Exited) {
            continue
        }
        $record.Process = $candidate
        $table[$candidate.Id] = $record
        Add-AncestryCandidate -ByParent $byParent -ParentId $record.ParentId -Candidate $record
    }
    if ($IsWindows) {
        # Use the table as a shortlist. Opening full handles on unrelated system
        # processes can fail. The walk validates each shortlisted child by handle.
        $timeout = Get-StopScanTimeout -Seconds $Seconds -Clock $Clock
        $hints = Get-CimInstance -ClassName Win32_Process -Property ProcessId,ParentProcessId,CreationDate -OperationTimeoutSec $timeout
        foreach ($hint in $hints) {
            $candidate = $table[[int]$hint.ProcessId]
            if ($null -ne $candidate) {
                $created[$candidate.Id] = $hint.CreationDate
                Add-AncestryCandidate -ByParent $byParent -ParentId $hint.ParentProcessId -Candidate $candidate
            }
        }
    }
    @{ Table = $table; ByParent = $byParent; Created = $created }
}

function Test-OlderThanParent {
    param([int]$Id, [object]$Created, [object]$Parent)
    # Windows keeps the ID of a parent that has exited and can give that ID to
    # a new process. A system process from boot then looks like a child of
    # vcpkg, denies its handle and never exits. The process table has its
    # creation time without a handle, in microseconds, so allow 1 ms.
    if ($null -eq $Created -or $null -eq $Parent.StartTime -or
        $Created.ToUniversalTime().AddMilliseconds(1) -ge $Parent.StartTime.ToUniversalTime()) {
        return $false
    }
    if (-not $OlderReported.ContainsKey($Id)) {
        $OlderReported[$Id] = $true
        Write-Host ("Not a child of vcpkg: process $Id was created $($Created.ToString('o')), " +
            "before process $($Parent.Process.Id) at $($Parent.StartTime.ToString('o'))")
    }
    $true
}

function Get-LiveSeeds {
    param([hashtable]$Table, [object[]]$Members, [hashtable]$Unidentified)
    foreach ($entry in $Members) {
        $current = $Table[$entry.Process.Id]
        if ($null -eq $current -or $null -eq $entry.StartTime) {
            continue
        }
        if ($IsWindows) {
            # The held process prevents reuse while we read the current object.
            $current = Read-ProcessRecord -Process $current -Unidentified $Unidentified
            if ($null -eq $current) {
                continue
            }
        }
        $liveStart = $current.StartTime
        if ($null -ne $liveStart -and $liveStart -eq $entry.StartTime -and -not $current.Exited) {
            if ($IsWindows -or (Test-LinuxWalkParent -Entry $entry -Unidentified $Unidentified)) {
                $entry
            }
        }
    }
}

function Test-LinuxWalkParent {
    param([object]$Entry, [hashtable]$Unidentified)
    # A parent can recycle while the rest of the snapshot is being read.
    $record = Read-ProcessRecord -Process $Entry.Process -Unidentified $Unidentified
    $null -ne $record -and -not $record.Exited -and $record.StartTime -eq $Entry.StartTime
}

function Read-TreeChild {
    param([object]$Candidate, [object]$Parent, [hashtable]$Seen, [hashtable]$Unidentified)
    $child = $Candidate
    if ($IsWindows) {
        if ($Seen.ContainsKey($Candidate.Id)) {
            return
        }
        $child = Read-ProcessRecord -Process $Candidate -Unidentified $Unidentified -IncludeParent
        if ($null -ne $child) {
            $child.Process = $Candidate
        }
    }
    if ($null -ne $child -and -not $child.Exited -and
        $child.ParentId -eq $Parent.Process.Id -and $child.StartTime -ge $Parent.StartTime) {
        return $child
    }
    if ($IsWindows) {
        $Candidate.Dispose()
    }
}

# Retain observed descendants when their parent exits. During polling, only
# live identities seed the walk. During a Windows stop, the held handles also
# let exited members seed it because their children keep the original PPID.
function Add-ProcessTree {
    param([object]$Root, [hashtable]$Seen, [hashtable]$Unidentified, [switch]$IncludeExitedParents,
        [int]$Seconds, [System.Diagnostics.Stopwatch]$Clock)
    $snapshot = Read-ProcessAncestry -Unidentified $Unidentified -Seconds $Seconds -Clock $Clock
    $members = @($Root) + @($Seen.Values)
    $generation = @(
        if ($IncludeExitedParents) {
            $members.Where({ $null -ne $_.StartTime })
        } else {
            Get-LiveSeeds -Table $snapshot.Table -Members $members -Unidentified $Unidentified
        }
    )
    for ($depth = 0; $depth -lt 64 -and $generation.Count -gt 0; $depth++) {
        $next = @()
        foreach ($entry in $generation) {
            foreach ($candidate in $snapshot.ByParent[$entry.Process.Id]) {
                if ($IsWindows -and
                    (Test-OlderThanParent -Id $candidate.Id -Created $snapshot.Created[$candidate.Id] -Parent $entry)) {
                    $candidate.Dispose()
                    continue
                }
                $child = Read-TreeChild -Candidate $candidate -Parent $entry -Seen $Seen -Unidentified $Unidentified
                if ($null -eq $child -or $child.Process.Id -eq $Root.Process.Id -or
                    ($Seen.ContainsKey($child.Process.Id) -and
                        $child.StartTime -eq $Seen[$child.Process.Id].StartTime)) {
                    continue
                }
                $Seen[$child.Process.Id] = $child
                if ($IsWindows -or (Test-LinuxWalkParent -Entry $child -Unidentified $Unidentified)) {
                    $next += $child
                }
            }
        }
        $generation = $next
    }
    if ($generation.Count -gt 0) {
        throw "vcpkg process ancestry exceeded 64 levels"
    }
}

# Wait up to $PollMilliseconds per pass, then read the process table.
function Wait-Attempt {
    param([object]$Root, [hashtable]$Seen, [hashtable]$Unidentified, [int]$Milliseconds)
    $clock = [System.Diagnostics.Stopwatch]::StartNew()
    $passes = [int][Math]::Ceiling($Milliseconds / $PollMilliseconds)
    for ($pass = 0; $pass -lt $passes; $pass++) {
        $left = $Milliseconds - $clock.ElapsedMilliseconds
        if ($left -le 0) {
            break
        }
        if ($Root.Process.WaitForExit([int][Math]::Min($PollMilliseconds, $left))) {
            return $true
        }
        # The attempt may have expired during that wait: give it up before another poll,
        # so a process table read that fails now cannot cost the retry.
        if ($Milliseconds - $clock.ElapsedMilliseconds -le 0) {
            return $false
        }
        try {
            Add-ProcessTree -Root $Root -Seen $Seen -Unidentified $Unidentified
        }
        catch {
            throw "poll process table read failed: $($_.Exception.Message)"
        }
    }
    $false
}

function Test-ProcessIdentity {
    param([object]$Entry, [hashtable]$Unidentified)
    if ($null -eq $Entry.StartTime) {
        return $false
    }
    try {
        $current = Find-ProcessById -Id $Entry.Process.Id
    }
    catch {
        Add-UnidentifiedReason -Unidentified $Unidentified -Id $Entry.Process.Id -Reason $_.Exception.Message
        return $false
    }
    if ($null -eq $current) {
        return $false
    }
    $record = Read-ProcessRecord -Process $current -Unidentified $Unidentified
    $null -ne $record -and $record.StartTime -eq $Entry.StartTime
}

function Wait-StoppedMembers {
    param([hashtable]$Stop, [int]$Seconds, [System.Diagnostics.Stopwatch]$Clock,
        [hashtable]$Unidentified)
    $errorsBeforeWait = $Stop.Errors.Count
    $running = @()
    foreach ($entry in $Stop.Waiting) {
        $member = $entry.Process
        try {
            $left = [Math]::Max(0, $Seconds * 1000 - $clock.ElapsedMilliseconds)
            $exited = $member.WaitForExit([int]$left)
            if (-not $IsWindows -and $null -ne $entry.StartTime) {
                # The .NET wait tracks a PID. Check the observed identity's exit.
                $record = Read-ProcessRecord -Process $member -Unidentified $Unidentified
                $exited = $null -eq $record -or $record.Exited -or $record.StartTime -ne $entry.StartTime
            }
            if (-not $exited) {
                $running += $member.Id
            }
        }
        catch {
            $Stop.Errors.Add("could not wait for vcpkg process $($member.Id): $($_.Exception.Message)")
        }
    }
    $Stop.Waiting.Clear()
    if ($running.Count -gt 0) {
        $Stop.Errors.Add("process(es) $($running -join ", ") of vcpkg still ran $Seconds s after the stop")
    }
    $Stop.Errors.Count -eq $errorsBeforeWait
}

function Stop-Members {
    param([object[]]$Members, [object]$Root, [hashtable]$Unidentified, [hashtable]$Stop,
        [int]$Seconds, [System.Diagnostics.Stopwatch]$Clock)
    foreach ($entry in $Members) {
        $member = $entry.Process
        $key = [ValueTuple[int, object]]::new($member.Id, $entry.StartTime)
        if (-not $Stop.Checked.Add($key)) {
            continue
        }
        try {
            # Start-Process holds the original Windows handle before resuming.
            # On Linux its own child's wait state guards against PID reuse.
            # Use that launch object even when the first identity read failed.
            $useLaunchObject = $entry -eq $Root -and $null -eq $entry.StartTime
            if ($useLaunchObject -or ($IsWindows -and $null -ne $entry.StartTime)) {
                $Stop.Waiting.Add($entry)
            }
            if (-not $useLaunchObject -and -not (Test-ProcessIdentity -Entry $entry -Unidentified $Unidentified)) {
                continue
            }
            if ($useLaunchObject -and $member.get_HasExited()) {
                continue
            }
            if (-not $IsWindows -and -not $useLaunchObject) {
                $Stop.Waiting.Add($entry)
            }
            if ($null -ne $Clock -and $Clock.ElapsedMilliseconds -ge $Seconds * 1000) {
                continue
            }
            # Linux signals non-child members by PID, so reuse between the
            # recheck and kill is possible. pidfd_open and
            # pidfd_send_signal would need native interop compiled by Add-Type.
            # Production runs on Windows, where the handle already blocks reuse.
            $member.Kill($true)
        }
        catch {
            # Kill(true) aggregates errors returned by KillTree, including
            # unobserved children. A bare Win32Exception opening the initial
            # handle (when none is held) means the tree walk never started.
            $Stop.Errors.Add("could not stop vcpkg process $($member.Id): $($_.Exception.Message)")
        }
    }
}

function Read-StopTree {
    param([object]$Root, [hashtable]$Seen, [hashtable]$Unidentified, [string]$Phase,
        [int]$Seconds, [System.Diagnostics.Stopwatch]$Clock, [hashtable]$Stop)
    try {
        Add-ProcessTree -Root $Root -Seen $Seen -Unidentified $Unidentified -IncludeExitedParents:$IsWindows -Seconds $Seconds -Clock $Clock
        if ($Clock.ElapsedMilliseconds -ge $Seconds * 1000) {
            throw "scan exceeded the ${Seconds} s stop budget"
        }
        return $true
    }
    catch {
        $Stop.Errors.Add("$Phase process table read failed: $($_.Exception.Message)")
        return $false
    }
}

function Stop-NewMembers {
    param([object]$Root, [hashtable]$Seen, [hashtable]$Unidentified,
        [int]$Seconds, [System.Diagnostics.Stopwatch]$Clock, [hashtable]$Stop)
    # Linux Kill(true) requests SIGSTOP before listing children. The signal
    # can return before the parent stops. A child born after the listing can
    # escape if reparenting removes its old PPID before the rescan.
    # A descendant that starts and loses an unobserved parent between scans
    # can escape on either platform.
    $afterExit = $false
    $deadline = $Seconds * 1000
    for ($pass = 0; $pass -lt 64; $pass++) {
        if ($Clock.ElapsedMilliseconds -ge $deadline) {
            $Stop.Errors.Add("post-kill pass skipped: the ${Seconds} s stop budget is spent")
            $null = Wait-StoppedMembers -Stop $Stop -Seconds $Seconds -Clock $Clock -Unidentified $Unidentified
            return
        }
        $checked = $Stop.Checked.Count
        $scanned = Read-StopTree -Root $Root -Seen $Seen -Unidentified $Unidentified -Phase post-kill -Seconds $Seconds -Clock $Clock -Stop $Stop
        Stop-Members -Members @($Seen.Values) -Root $Root -Unidentified $Unidentified -Stop $Stop -Clock $Clock -Seconds $Seconds
        $added = $Stop.Checked.Count -ne $checked
        if ($scanned -and $added -and -not $afterExit) {
            continue
        }
        if ($scanned -and $afterExit -and -not $added) {
            return
        }
        $allExited = Wait-StoppedMembers -Stop $Stop -Seconds $Seconds -Clock $Clock -Unidentified $Unidentified
        if (-not $scanned -or -not $allExited -or -not $IsWindows) {
            return
        }
        # An empty scan while a kill is still in flight cannot settle Windows
        # cleanup. The held handles let the next pass walk from exited parents.
        $afterExit = $true
    }
    $Stop.Errors.Add("vcpkg process tree did not settle within the stop scan limit or $Seconds s")
    $null = Wait-StoppedMembers -Stop $Stop -Seconds $Seconds -Clock $Clock -Unidentified $Unidentified
}

function Get-MissingParentChildren {
    param([object]$Root, [hashtable]$Unidentified, [int]$Seconds, [System.Diagnostics.Stopwatch]$Clock)
    # The walk never went below a child it could not identify. Windows keeps the
    # parent ID after that child exits, so the process table still names what it
    # left behind. A process older than vcpkg cannot descend from it.
    if (-not $IsWindows) {
        return
    }
    $timeout = Get-StopScanTimeout -Seconds $Seconds -Clock $Clock
    $rows = Get-CimInstance -ClassName Win32_Process -Property ProcessId,ParentProcessId,CreationDate -OperationTimeoutSec $timeout -ErrorAction Stop
    foreach ($row in $rows) {
        $parentId = [int]$row.ParentProcessId
        if ($Unidentified.ContainsKey($parentId) -and
            -not (Test-OlderThanParent -Id $row.ProcessId -Created $row.CreationDate -Parent $Root)) {
            @{ Id = [int]$row.ProcessId; ParentId = $parentId }
        }
    }
}

function Wait-MissingCandidates {
    param([object]$Root, [hashtable]$Unidentified, [hashtable]$Seen,
        [int]$Seconds, [System.Diagnostics.Stopwatch]$Clock)
    # A child that is exiting denies its handle and can stay in the process
    # table for a moment after vcpkg succeeds, or first show up in the final
    # scan. Give it, and any child it leaves behind, the rest of the stop
    # budget to disappear. Never forgive a launch failure or an ID that is
    # still in use at the deadline. Without a start time for these IDs, a reuse
    # that also ended before the last look cannot be told apart.
    if ($Unidentified.ContainsKey($Root.Process.Id) -or $Unidentified.Count -gt 64) {
        return $false
    }
    $budget = 1000 * $Seconds
    $passes = [int][Math]::Ceiling($budget / $GonePollMilliseconds) + 1
    $present = $true
    $orphans = @()
    for ($pass = 0; $pass -lt $passes -and $present; $pass++) {
        if ($pass -gt 0) {
            $left = $budget - $Clock.ElapsedMilliseconds
            if ($left -le 0) {
                break
            }
            Start-Sleep -Milliseconds ([Math]::Min($GonePollMilliseconds, $left))
        }
        $present = $false
        foreach ($id in $Unidentified.Keys) {
            try {
                $current = Find-ProcessById -Id $id
            }
            catch {
                Add-UnidentifiedReason -Unidentified $Unidentified -Id $id -Reason $_.Exception.Message
                return $false
            }
            if ($null -ne $current) {
                $current.Dispose()
                $present = $true
            }
        }
        if ($present) {
            continue
        }
        try {
            $orphans = @(Get-MissingParentChildren -Root $Root -Unidentified $Unidentified -Seconds $Seconds -Clock $Clock)
        }
        catch {
            foreach ($id in $Unidentified.Keys) {
                Add-UnidentifiedReason -Unidentified $Unidentified -Id $id -Reason "child scan failed: $($_.Exception.Message)"
            }
            return $false
        }
        $present = $orphans.Count -gt 0
    }
    foreach ($orphan in $orphans) {
        Add-UnidentifiedReason -Unidentified $Unidentified -Id $orphan.ParentId -Reason "its child process $($orphan.Id) still ran"
    }
    # A lookup that ends after the deadline proves nothing about the deadline.
    if ($present -or $Clock.ElapsedMilliseconds -ge $budget) {
        return $false
    }
    # Clearing a vanished candidate must not bypass cleanup of a separate
    # tracked child. The retained Windows handles refer to the original processes.
    foreach ($entry in $Seen.Values) {
        try {
            if (-not $entry.Process.get_HasExited()) {
                return $false
            }
        }
        catch {
            Add-UnidentifiedReason -Unidentified $Unidentified -Id $entry.Process.Id -Reason $_.Exception.Message
            return $false
        }
    }
    return $true
}

function Stop-ProcessTree {
    param([object]$Root, [hashtable]$Seen, [hashtable]$Unidentified, [int]$Seconds, [switch]$CleanExit)
    $stop = @{
        Errors = [System.Collections.Generic.List[string]]::new()
        Waiting = [System.Collections.Generic.List[object]]::new()
        Checked = [System.Collections.Generic.HashSet[ValueTuple[int, object]]]::new()
    }
    $clock = [System.Diagnostics.Stopwatch]::StartNew()
    $null = Read-StopTree -Root $Root -Seen $Seen -Unidentified $Unidentified -Phase final -Seconds $Seconds -Clock $clock -Stop $stop
    # Still issue the initial kills for held processes when a scan fails.
    Stop-Members -Members (@($Root) + @($Seen.Values)) -Root $Root -Unidentified $Unidentified -Stop $stop
    Stop-NewMembers -Root $Root -Seen $Seen -Unidentified $Unidentified -Seconds $Seconds -Clock $clock -Stop $stop
    # Judge the candidates only now: the final scans can add one too.
    if ($CleanExit -and $stop.Errors.Count -eq 0 -and $Unidentified.Count -gt 0 -and
        (Wait-MissingCandidates -Root $Root -Unidentified $Unidentified -Seen $Seen -Seconds $Seconds -Clock $clock)) {
        $Unidentified.Clear()
    }
    foreach ($id in $Unidentified.Keys) {
        $failure = $Unidentified[$id]
        $reason = $failure.Reasons -join " | "
        if ($failure.More -gt 0) {
            $reason += " (+$($failure.More) more)"
        }
        $stop.Errors.Add("could not verify identity of vcpkg process ${id}: $reason")
    }
    if ($stop.Errors.Count -gt 0) {
        throw ($stop.Errors -join " | ")
    }
}

# Seconds to wait before the next attempt, or -1 when there is none. The first
# retry always runs. A later one runs only after an attempt that exited by
# itself, and only if it starts inside the time that one hung attempt and its
# stop may take, so failing attempts never take longer than two hung ones.
function Get-RetryPause {
    param([int]$Attempt, [bool]$Exited, [double]$ElapsedSeconds)
    if ($Attempt -ge $Attempts -or ($Attempt -gt 1 -and -not $Exited)) {
        return -1
    }
    if (-not $Exited) {
        return 0
    }
    $pause = $RetryPauseSeconds * [Math]::Pow(3, $Attempt - 1)
    $left = [Math]::Floor($AttemptSeconds + $StopSeconds - $ElapsedSeconds)
    if ($Attempt -eq 1) {
        return [int][Math]::Max(0, [Math]::Min($pause, $left))
    }
    if ($pause -gt $left) {
        return -1
    }
    [int]$pause
}

function Read-VcpkgPortManifest {
    param([string]$ManifestPath)
    if (-not (Test-Path -LiteralPath $ManifestPath -PathType Leaf)) {
        throw "missing vcpkg port manifest: $ManifestPath"
    }
    $raw = Get-Content -LiteralPath $ManifestPath -Raw -Encoding utf8
    if ([string]::IsNullOrWhiteSpace($raw)) {
        throw "empty vcpkg port manifest: $ManifestPath"
    }
    $manifest = ConvertFrom-Json -InputObject $raw -AsHashtable -ErrorAction Stop
    if ($manifest -isnot [System.Collections.IDictionary]) {
        throw "vcpkg port manifest is not a JSON object: $ManifestPath"
    }
    return $manifest
}

function Read-VcpkgPortSuffix {
    param([System.Collections.IDictionary]$Manifest, [string]$ManifestPath)
    if (-not $Manifest.ContainsKey('port-version')) {
        return ''
    }
    $portVersion = $Manifest['port-version']
    $allowed = $portVersion -is [int] -or $portVersion -is [long] -or $portVersion -is [string]
    if (-not $allowed -or "$portVersion" -notmatch '^[0-9]+$') {
        throw "unreadable port-version in $ManifestPath"
    }
    return "#$portVersion"
}

function Read-VcpkgPortVersion {
    param([string]$VcpkgRoot, [string]$Port)
    $manifestPath = [IO.Path]::Combine($VcpkgRoot, 'ports', $Port, 'vcpkg.json')
    $manifest = Read-VcpkgPortManifest -ManifestPath $manifestPath
    $versionValue = $null
    foreach ($field in 'version', 'version-semver', 'version-date', 'version-string') {
        if ($manifest.ContainsKey($field)) {
            $candidate = $manifest[$field]
            if ($candidate -isnot [string] -or [string]::IsNullOrWhiteSpace($candidate)) {
                throw "unreadable $field in $manifestPath"
            }
            $versionValue = $candidate.Trim()
            break
        }
    }
    if ($null -eq $versionValue -or $versionValue -match '(^#|#$|\s)') {
        throw "unreadable or missing version in $manifestPath"
    }
    $suffix = Read-VcpkgPortSuffix -Manifest $manifest -ManifestPath $manifestPath
    return ("$versionValue$suffix" -replace '#', '-')
}

function Get-ZimgVcpkgCacheKey {
    param([string]$TargetTriplet)
    $cleanTriplet = $TargetTriplet.Trim()
    if ([string]::IsNullOrWhiteSpace($cleanTriplet) -or $cleanTriplet -match '\s') {
        throw "unreadable vcpkg triplet: '$TargetTriplet'"
    }
    $vcpkgRoot = $env:VCPKG_INSTALLATION_ROOT
    if ([string]::IsNullOrWhiteSpace($vcpkgRoot) -or
        -not (Test-Path -LiteralPath $vcpkgRoot -PathType Container)) {
        throw "VCPKG_INSTALLATION_ROOT is missing or not a directory: '$vcpkgRoot'"
    }
    $commitLines = @(& git -C $vcpkgRoot rev-parse HEAD)
    if ($LASTEXITCODE -ne 0 -or $commitLines.Count -ne 1) {
        throw "git rev-parse HEAD failed in '$vcpkgRoot' (exit $LASTEXITCODE)"
    }
    $commit = "$($commitLines[0])".Trim()
    if ($commit -notmatch '^[0-9a-fA-F]{7,64}$') {
        throw "unreadable vcpkg commit in '$vcpkgRoot': '$commit'"
    }
    $zimgVersion = Read-VcpkgPortVersion -VcpkgRoot $vcpkgRoot -Port 'zimg'
    $pkgconfVersion = Read-VcpkgPortVersion -VcpkgRoot $vcpkgRoot -Port 'pkgconf'
    return "vmaf-zimg-vcpkg-v1-$cleanTriplet-$commit-$zimgVersion-$pkgconfVersion"
}

function Format-AssetCacheUrl {
    param([string]$AssetsPath)
    $forward = ($AssetsPath -replace '\\', '/').TrimEnd('/')
    if ($forward.StartsWith('//')) {
        return "file:$forward/"
    }
    if ($forward.StartsWith('/')) {
        return "file://$forward/"
    }
    return "file:///$forward/"
}

function Initialize-VcpkgCache {
    param([string]$RootPath)
    if ([string]::IsNullOrWhiteSpace($RootPath)) {
        throw 'CacheRoot must not be empty'
    }
    $resolvedRoot = [IO.Path]::GetFullPath($RootPath, $PWD.ProviderPath)
    $binaryDir = [IO.Path]::Combine($resolvedRoot, 'binary')
    $assetsDir = [IO.Path]::Combine($resolvedRoot, 'assets')
    $null = New-Item -ItemType Directory -Force -Path $binaryDir, $assetsDir
    $binaryCount = @(Get-ChildItem -LiteralPath $binaryDir -Recurse -File -Force).Count
    $assetCount = @(Get-ChildItem -LiteralPath $assetsDir -Recurse -File -Force).Count
    $assetUrl = Format-AssetCacheUrl -AssetsPath $assetsDir
    $env:VCPKG_BINARY_SOURCES = "clear;files,$binaryDir,readwrite"
    $env:X_VCPKG_ASSET_SOURCES = "clear;x-azurl,$assetUrl,,readwrite"
    Write-Host "vcpkg cache at ${resolvedRoot}: $binaryCount binary file(s), $assetCount asset file(s)"
}

if ($PrintCacheKey) {
    Write-Output (Get-ZimgVcpkgCacheKey -TargetTriplet $Triplet)
    exit 0
}

if ($PSBoundParameters.ContainsKey('CacheRoot')) {
    Initialize-VcpkgCache -RootPath $CacheRoot
}

# A vcpkg download can hang without end: on 2026-12-02 one stopped at
# `Downloading msys2-coreutils-8.32-5` until the job's 120-minute limit (job
# 143457007517). Each attempt therefore runs as a child process with a time
# limit, and a stopped or failed attempt is tried again. vcpkg writes a
# download to a part file named after its process ID and renames it only when
# it is complete, so a stopped attempt leaves nothing the next one reads.
$vcpkg = (Get-Command vcpkg -CommandType Application -TotalCount 1).Source
$arguments = 'install', "zimg:$Triplet", "pkgconf:$Triplet"
$sinceStart = [Diagnostics.Stopwatch]::StartNew()
for ($attempt = 1; $attempt -le $Attempts; $attempt++) {
    $process = Start-Process -FilePath $vcpkg -ArgumentList $arguments -NoNewWindow -PassThru
    $seen = @{}
    $unidentified = @{}
    $rootRecord = Read-ProcessRecord -Process $process -Unidentified $unidentified -HoldHandle
    $rootStartTime = if ($null -ne $rootRecord) { $rootRecord.StartTime }
    $root = [pscustomobject]@{ Process = $process; StartTime = $rootStartTime }
    $exited = $false
    $waitError = $null
    $stopError = $null
    $cleanExit = $false
    try {
        $exited = Wait-Attempt -Root $root -Seen $seen -Unidentified $unidentified -Milliseconds ($AttemptSeconds * 1000)
    }
    catch {
        $waitError = $_.Exception.Message
    }
    if ($exited) {
        $preStatus = Read-ExitStatus -Process $process
        $cleanExit = $preStatus.Exited -and $preStatus.ExitCode -eq 0
        if ($cleanExit) {
            # Only Windows can discover new children by walking an exited
            # parent. The Linux stand-in still settles every recorded process.
            if (-not $IsWindows -and $seen.Count -eq 0 -and $unidentified.Count -eq 0) {
                break
            }
        }
        $detail = if ($preStatus.Exited) {
            $preStatus.ExitCode
        } elseif ($null -ne $preStatus.Error) {
            "with unknown status: $($preStatus.Error)"
        } else {
            "with unknown status"
        }
    }
    try {
        Stop-ProcessTree -Root $root -Seen $seen -Unidentified $unidentified -Seconds $StopSeconds -CleanExit:$cleanExit
    }
    catch {
        $stopError = $_.Exception.Message
    }
    if ($cleanExit -and $null -eq $stopError) {
        Write-Host "Final process scan after vcpkg exit 0: no known process left"
        break
    }
    $postStatus = Read-ExitStatus -Process $process
    $exitCode = $postStatus.ExitCode
    $statusReadError = $postStatus.Error
    $preStatusError = if ($exited) { $preStatus.Error }
    $reason = if ($null -ne $waitError) {
        "wait failed: $waitError"
    } elseif ($null -ne $preStatusError) {
        $statusDetail = "could not read vcpkg exit status: $preStatusError"
        if ($null -ne $exitCode) {
            $statusDetail += "; read after the stop: exit code $exitCode"
        } elseif ($null -ne $statusReadError) {
            $statusDetail += "; read after the stop failed: $statusReadError"
        }
        "exited with unknown status ($statusDetail)"
    } elseif ($exited -and $null -ne $exitCode) {
        "exited $exitCode"
    } elseif ($exited -and $null -ne $preStatus.ExitCode) {
        "exited $($preStatus.ExitCode)"
    } elseif ($exited) {
        "exited with unknown status"
    } else {
        "ran past $AttemptSeconds s"
    }
    if (-not $exited -and $null -ne $exitCode) {
        $reason += " (exit code $exitCode)"
    }
    if ($null -eq $preStatusError -and $null -ne $statusReadError) {
        $reason += " (could not read vcpkg exit status: $statusReadError)"
    }
    $failure = "vcpkg install failed for $Triplet after $attempt attempt(s). Last attempt $reason"
    if ($null -ne $stopError) {
        throw "$failure. Cleanup failed: $stopError"
    }
    if ($null -ne $waitError) {
        throw $failure
    }
    if ($exited) {
        Write-Warning "vcpkg install attempt $attempt of $Attempts for $Triplet exited $detail"
    }
    if (-not $exited) {
        # vcpkg can exit 0 on its own between the timed wait and the stop.
        $raced = $exitCode -eq 0
        if ($raced) {
            break
        }
        Write-Warning "vcpkg install attempt $attempt of $Attempts for $Triplet ran past $AttemptSeconds s; stopped it and its child processes"
    }
    $pause = Get-RetryPause -Attempt $attempt -Exited $exited -ElapsedSeconds $sinceStart.Elapsed.TotalSeconds
    if ($pause -lt 0) {
        throw $failure
    }
    if ($pause -gt 0) {
        Write-Host "Waiting $pause s before vcpkg install attempt $($attempt + 1) of $Attempts"
        Start-Sleep -Seconds $pause
    }
}

$prefix = "$env:VCPKG_INSTALLATION_ROOT/installed/$Triplet" -replace '\\', '/'
$pkgconf = "$prefix/tools/pkgconf/pkgconf.exe"
$pcDir = "$prefix/lib/pkgconfig"
$searchPath = if ($env:PKG_CONFIG_PATH) { "$pcDir;$env:PKG_CONFIG_PATH" } else { $pcDir }

foreach ($file in "$prefix/lib/pkgconfig/zimg.pc", "$prefix/debug/lib/pkgconfig/zimg.pc") {
    if (Test-Path $file) {
        $text = (Get-Content -Raw $file) -replace '-lstdc\+\+', ''
        Set-Content -NoNewline -Path $file -Value $text
    }
}

$env:PKG_CONFIG_PATH = $searchPath
& $pkgconf --exists 'zimg >= 2.7'
if ($LASTEXITCODE -ne 0) {
    throw "$pkgconf cannot resolve zimg >= 2.7 from $pcDir (exit $LASTEXITCODE)"
}
$staticLibs = & $pkgconf --static --libs zimg
if ($LASTEXITCODE -ne 0 -or "$staticLibs" -match 'stdc\+\+') {
    throw "zimg.pc still asks a static link for libstdc++: $staticLibs"
}
$version = & $pkgconf --modversion zimg
if ($LASTEXITCODE -ne 0) {
    throw "$pkgconf could not report the zimg version (exit $LASTEXITCODE)"
}
Write-Host "zimg $version through $pkgconf"

Add-Content -Path $env:GITHUB_ENV -Value "PKG_CONFIG=$pkgconf"
Add-Content -Path $env:GITHUB_ENV -Value "PKG_CONFIG_PATH=$searchPath"
