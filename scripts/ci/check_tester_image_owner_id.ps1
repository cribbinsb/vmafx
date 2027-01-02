# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
#
# Extract and execute the two Windows PowerShell attestation owner-ID check
# blocks from docs/usage/tester-image.md against a local `gh` stub (issue 3636).
#
# Compatible with Windows PowerShell 5.1 (Desktop) and PowerShell 7 (Core):
# uses no `??`, ternary `?:`, `&&`/`||` pipeline chains, or `-AsHashtable`.
#
# Positive case:
#   - one entry with owner 340303765 and exit 0 passes without throwing.
# Negative cases:
#   - one entry with owner 288567244 and exit 0 throws;
#   - one valid entry (owner 340303765) with exit 1 throws;
#   - missing file, unclosed block, or block count other than two exits 1.
# Boundary cases:
#   - empty JSON array [] with exit 0 throws;
#   - planted single-parenthesis @(gh ... | ConvertFrom-Json) variant on []
#     with exit 0 does NOT throw on Windows PowerShell 5.1 (Desktop), proving
#     the 5.1 job detects removal of the inner parentheses (skipped on Core).
#
# Usage:
#   powershell -NoProfile -File scripts/ci/check_tester_image_owner_id.ps1 [-Path <markdown-file>]

[CmdletBinding()]
param(
    [Parameter(Mandatory = $false)]
    [string]$Path = (Join-Path -Path $PSScriptRoot -ChildPath '../../docs/usage/tester-image.md')
)

$ErrorActionPreference = 'Stop'

$MaxFileLines = 10000
$MaxBlockLines = 32
$ExpectedBlocks = 2
$MaxCases = 4
$ExpectedThrowMessage = 'Attestation owner-ID verification failed.'

$script:StubJson = '[]'
$script:StubExitCode = 0
$script:StubCalls = 0

function gh {
    $script:StubCalls += 1
    $global:LASTEXITCODE = $script:StubExitCode
    Write-Output $script:StubJson
}

function Get-AttestationBlocks {
    param(
        [Parameter(Mandatory = $true)] [string]$MarkdownPath,
        [Parameter(Mandatory = $true)] [int]$LineLimit,
        [Parameter(Mandatory = $true)] [int]$BlockLineLimit
    )

    if (-not (Test-Path -LiteralPath $MarkdownPath -PathType Leaf)) {
        throw "Markdown file not found: '$MarkdownPath'."
    }

    $lines = @(Get-Content -LiteralPath $MarkdownPath -Encoding UTF8)
    if ($lines.Count -gt $LineLimit) {
        throw "File '$MarkdownPath' has $($lines.Count) lines, exceeding bound of $LineLimit."
    }

    $blocks = New-Object System.Collections.Generic.List[string]
    $current = New-Object System.Collections.Generic.List[string]
    $inBlock = $false
    $startLine = 0
    $endMarker = "{ throw 'Attestation owner-ID verification failed.' }"
    $count = $lines.Count

    for ($i = 0; $i -lt $count -and $i -lt $LineLimit; $i++) {
        $line = [string]$lines[$i]
        # Match `@((gh ...` and single-paren `@(gh ...` so removing inner parens reaches Case 1.
        $isStart = $line.StartsWith('$att = @((gh attestation verify', [System.StringComparison]::Ordinal) -or
            $line.StartsWith('$att = @(gh attestation verify', [System.StringComparison]::Ordinal)

        if ($isStart) {
            if ($inBlock) {
                throw "Unclosed attestation block starting at line $startLine before line $($i + 1) in '$MarkdownPath'."
            }
            $current.Clear()
            $inBlock = $true
            $startLine = $i + 1
        }

        if ($inBlock) {
            if ($current.Count -ge $BlockLineLimit) {
                throw "Attestation block starting at line $startLine in '$MarkdownPath' exceeds $BlockLineLimit lines."
            }
            $current.Add($line)
            if ($line.IndexOf($endMarker, [System.StringComparison]::Ordinal) -ge 0) {
                $blocks.Add(($current.ToArray() -join "`n"))
                $inBlock = $false
            }
        }
    }

    if ($inBlock) {
        throw "Unclosed attestation block starting at line $startLine in '$MarkdownPath'."
    }

    return $blocks.ToArray()
}

function ConvertTo-ExecutableBlock {
    param(
        [Parameter(Mandatory = $true)]
        [string]$BlockText
    )

    return $BlockText.Replace('<ARCH>', 'x64').Replace('<VERSION>', 'v0.1.0')
}

function ConvertTo-SingleParenBlock {
    param(
        [Parameter(Mandatory = $true)]
        [string]$BlockText
    )

    $doubleOpen = '@((gh attestation verify'
    $singleOpen = '@(gh attestation verify'
    $doubleClose = '| ConvertFrom-Json))'
    $singleClose = '| ConvertFrom-Json)'

    $openIdx = $BlockText.IndexOf($doubleOpen, [System.StringComparison]::Ordinal)
    $closeIdx = $BlockText.IndexOf($doubleClose, [System.StringComparison]::Ordinal)
    if ($openIdx -ge 0 -and $closeIdx -gt $openIdx) {
        $withSingleClose = $BlockText.Substring(0, $closeIdx) +
            $singleClose +
            $BlockText.Substring($closeIdx + $doubleClose.Length)
        return $withSingleClose.Substring(0, $openIdx) +
            $singleOpen +
            $withSingleClose.Substring($openIdx + $doubleOpen.Length)
    }

    if (
        $BlockText.IndexOf($singleOpen, [System.StringComparison]::Ordinal) -ge 0 -and
        $BlockText.IndexOf($singleClose, [System.StringComparison]::Ordinal) -ge 0
    ) {
        return $BlockText
    }

    throw 'Cannot construct planted single-parenthesis variant from block 1.'
}

function Invoke-BlockCase {
    param(
        [Parameter(Mandatory = $true)] [string]$Label,
        [Parameter(Mandatory = $true)] [string]$BlockText,
        [Parameter(Mandatory = $true)] [string]$JsonOutput,
        [Parameter(Mandatory = $true)] [int]$ExitCode,
        [Parameter(Mandatory = $true)] [bool]$ShouldThrow,
        [Parameter(Mandatory = $true)] [string]$ExpectedMessage
    )

    $prepared = ConvertTo-ExecutableBlock -BlockText $BlockText
    $script:StubJson = $JsonOutput
    $script:StubExitCode = $ExitCode
    $script:StubCalls = 0
    $threw = $false
    $actualMessage = ''

    try {
        $scriptBlock = [scriptblock]::Create($prepared)
        $null = & $scriptBlock
    } catch {
        $threw = $true
        $actualMessage = [string]$_.Exception.Message
    } finally {
        $global:LASTEXITCODE = 0
    }

    if ($script:StubCalls -ne 1) {
        if ($threw) {
            Write-Host "FAIL: $Label (error before single gh stub call [calls=$($script:StubCalls)]: $actualMessage)"
        } else {
            Write-Host "FAIL: $Label (expected 1 gh stub call, observed $($script:StubCalls))"
        }
        return $false
    }

    if ($ShouldThrow) {
        if ($threw -and $actualMessage -eq $ExpectedMessage) {
            Write-Host "PASS: $Label (threw '$ExpectedMessage')"
            return $true
        }
        if (-not $threw) {
            Write-Host "FAIL: $Label (expected throw '$ExpectedMessage', but block did not throw)"
            return $false
        }
        Write-Host "FAIL: $Label (threw unexpected error '$actualMessage')"
        return $false
    }

    if (-not $threw) {
        Write-Host "PASS: $Label (completed without throwing)"
        return $true
    }
    Write-Host "FAIL: $Label (expected no throw, but threw '$actualMessage')"
    return $false
}

try {
    [string[]]$blocks = @(
        Get-AttestationBlocks `
            -MarkdownPath $Path `
            -LineLimit $MaxFileLines `
            -BlockLineLimit $MaxBlockLines
    )
} catch {
    [Console]::Error.WriteLine("ERROR: $($_.Exception.Message)")
    $global:LASTEXITCODE = 1
    exit 1
}

if ($blocks.Count -ne $ExpectedBlocks) {
    [Console]::Error.WriteLine("ERROR: Expected exactly two blocks in '$Path', found $($blocks.Count).")
    $global:LASTEXITCODE = 1
    exit 1
}

$validEntryJson = '[{"verificationResult":{"signature":{"certificate":{"sourceRepositoryOwnerIdentifier":"340303765"}}}}]'
$wrongOwnerJson = '[{"verificationResult":{"signature":{"certificate":{"sourceRepositoryOwnerIdentifier":"288567244"}}}}]'

$cases = @(
    @{
        Name = 'empty-array-exit-0'
        Json = '[]'
        ExitCode = 0
        ShouldThrow = $true
    },
    @{
        Name = 'valid-owner-340303765-exit-0'
        Json = $validEntryJson
        ExitCode = 0
        ShouldThrow = $false
    },
    @{
        Name = 'wrong-owner-288567244-exit-0'
        Json = $wrongOwnerJson
        ExitCode = 0
        ShouldThrow = $true
    },
    @{
        Name = 'valid-owner-340303765-exit-1'
        Json = $validEntryJson
        ExitCode = 1
        ShouldThrow = $true
    }
)

$allPassed = $true
for ($b = 0; $b -lt $ExpectedBlocks; $b++) {
    $blockNum = $b + 1
    for ($c = 0; $c -lt $MaxCases; $c++) {
        $case = $cases[$c]
        $ok = Invoke-BlockCase `
            -Label "block $blockNum case $($case.Name)" `
            -BlockText $blocks[$b] `
            -JsonOutput ([string]$case.Json) `
            -ExitCode ([int]$case.ExitCode) `
            -ShouldThrow ([bool]$case.ShouldThrow) `
            -ExpectedMessage $ExpectedThrowMessage
        if (-not $ok) {
            $allPassed = $false
        }
    }
}

try {
    $plantedBlock = ConvertTo-SingleParenBlock -BlockText $blocks[0]
} catch {
    [Console]::Error.WriteLine("ERROR: $($_.Exception.Message)")
    $global:LASTEXITCODE = 1
    exit 1
}

$edition = [string]$PSVersionTable.PSEdition
if ($edition -eq 'Desktop') {
    $plantedOk = Invoke-BlockCase `
        -Label 'planted single-parenthesis block 1 case empty-array-exit-0' `
        -BlockText $plantedBlock `
        -JsonOutput '[]' `
        -ExitCode 0 `
        -ShouldThrow $false `
        -ExpectedMessage $ExpectedThrowMessage
    if (-not $plantedOk) {
        $allPassed = $false
    }
} else {
    Write-Host "SKIP: planted single-parenthesis block 1 case empty-array-exit-0 (applies only to Windows PowerShell 5.1 Desktop; current PSEdition is '$edition')"
}

if (-not $allPassed) {
    $global:LASTEXITCODE = 1
    exit 1
}

$global:LASTEXITCODE = 0
exit 0
