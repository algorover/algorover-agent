#Requires -Version 5.1
<#
.SYNOPSIS
    Build the AlgoRover Live Windows platform artifact.

.DESCRIPTION
    Locates a usable CPython 3.12 and runs packaging/build_windows_platform.py.
    The product version comes from packaging/live/VERSION (one SemVer line, not JSON).
    Backtest-core identity is built from the vendor submodule, then passed explicitly
    to packaging/build_delivery.py platform. Run from any directory.

.PARAMETER Python
    Explicit CPython 3.12 interpreter. Also accepted via ALGOROVER_PYTHON.

.PARAMETER Output
    Parent of the existing live/<target> artifact directory. Omit this to keep
    dist/runtime-artifacts. Staging still uses the short Windows .build home.
#>
[CmdletBinding()]
param(
    [string]$Python,
    [string]$ManagedPython,
    [switch]$ReuseDashboardDeps,
    [switch]$NoReuseDashboardDeps,
    [string]$UvCache,
    [string]$TargetId,
    [string]$Output
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot

function Test-CPython312 {
    param([Parameter(Mandatory = $true)][string]$Candidate)
    if (-not (Test-Path -LiteralPath $Candidate)) {
        return $false
    }
    $normalized = [System.IO.Path]::GetFullPath($Candidate)
    if ($normalized -match '(?i)\\WindowsApps\\python(?:3)?\.exe$') {
        return $false
    }
    & $Candidate -c "import sys; raise SystemExit(0 if sys.version_info[:2] == (3, 12) else 1)" 2>$null
    return $LASTEXITCODE -eq 0
}

function Find-CPython312 {
    $candidates = @()
    if ($Python) { $candidates += $Python }
    if ($env:ALGOROVER_PYTHON) { $candidates += $env:ALGOROVER_PYTHON }
    $candidates += (Join-Path $RepoRoot ".venv\Scripts\python.exe")
    foreach ($existing in $candidates) {
        if (Test-CPython312 $existing) {
            return (Resolve-Path -LiteralPath $existing).Path
        }
    }
    $uv = Get-Command uv -ErrorAction SilentlyContinue
    if ($null -ne $uv) {
        $found = & $uv.Source python find 3.12 2>$null
        if ($LASTEXITCODE -eq 0 -and $found -and (Test-CPython312 $found.Trim())) {
            return $found.Trim()
        }
    }
    throw "CPython 3.12 not found. Pass -Python or set ALGOROVER_PYTHON to a real interpreter (not WindowsApps python.exe or a broken uv trampoline)."
}

$Interpreter = Find-CPython312
$Helper = Join-Path $PSScriptRoot "build_windows_platform.py"
$Arguments = @($Helper)
if ($TargetId) { $Arguments += @("--target-id", $TargetId) }
if ($ManagedPython) { $Arguments += @("--managed-python", $ManagedPython) }
if ($ReuseDashboardDeps) { $Arguments += "--reuse-dashboard-deps" }
if ($NoReuseDashboardDeps) { $Arguments += "--no-reuse-dashboard-deps" }
if ($UvCache) { $Arguments += @("--uv-cache", $UvCache) }
if ($Output) { $Arguments += @("--output", $Output) }

Set-Location -LiteralPath $RepoRoot
# uv and the packager write progress to stderr; do not treat that as a terminating error.
$previous = $ErrorActionPreference
$ErrorActionPreference = "Continue"
try {
    & $Interpreter @Arguments
    exit $LASTEXITCODE
} finally {
    $ErrorActionPreference = $previous
}
