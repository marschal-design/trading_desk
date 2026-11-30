# =============================================================================
# setup.ps1 - Desk Platform bootstrap (run this once after git pull)
# =============================================================================
# The single entry point: check Python 3.12, then launch the setup wizard.
# The wizard handles everything else (choose MT5 location, install uv, sync the
# project dependencies, clone the 8 MT5 terminals).
#
# Usage (Windows PowerShell 5.1 - use `powershell`, NOT `pwsh`):
#   powershell -ExecutionPolicy Bypass -File setup.ps1
# =============================================================================

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$CodeRoot = Join-Path $RepoRoot "desk\code"

function Write-Step([string]$Text) {
    Write-Host ""
    Write-Host ("==> " + $Text) -ForegroundColor Cyan
}

Write-Host "Desk Platform - Setup" -ForegroundColor Green
Write-Host "=====================" -ForegroundColor Green

# -----------------------------------------------------------------------------
# 1. Locate a Python 3.12 interpreter
# -----------------------------------------------------------------------------
Write-Step "Looking for Python 3.12..."

$Python = $null

# Prefer the Windows Python launcher (`py -3.12`) - it's the canonical entry on
# a standard Python install and avoids PATH ambiguity.
$pyLauncher = Get-Command py -ErrorAction SilentlyContinue
if ($pyLauncher) {
    & py -3.12 -c "import sys; sys.exit(0)" 2>$null
    if ($LASTEXITCODE -eq 0) {
        $Python = "py -3.12"
    }
}

# Fallback: a plain `python` on PATH that is >= 3.12
if (-not $Python) {
    $pythonCmd = Get-Command python -ErrorAction SilentlyContinue
    if ($pythonCmd) {
        $ver = & python -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')" 2>$null
        if ($ver -and [version]$ver -ge [version]"3.12") {
            $Python = "python"
        }
    }
}

if (-not $Python) {
    Write-Host ""
    Write-Host "Python 3.12 was not found." -ForegroundColor Red
    Write-Host ""
    Write-Host "Install Python 3.12 and try again:" -ForegroundColor Yellow
    Write-Host "  winget install Python.Python.3.12" -ForegroundColor Yellow
    Write-Host "  (or download from https://www.python.org/downloads/)" -ForegroundColor Yellow
    Write-Host ""
    Write-Host "During installation, tick: 'Add python.exe to PATH'." -ForegroundColor Yellow
    exit 1
}

Write-Host "Found: $Python" -ForegroundColor Green

# -----------------------------------------------------------------------------
# 2. Launch the setup wizard (it installs uv + syncs deps + clones terminals)
# -----------------------------------------------------------------------------
Write-Step "Starting the setup wizard..."

# NOTE: run as a MODULE from desk/code, NOT as a direct script path. Running
# `python scripts/setup_desk.py` puts `scripts/` on sys.path, where
# `scripts/operator.py` shadows the stdlib `operator` module and breaks tkinter.
Push-Location $CodeRoot
try {
    if ($Python -eq "py -3.12") {
        & py -3.12 -m scripts.setup_desk
    } else {
        & python -m scripts.setup_desk
    }
    $exitCode = $LASTEXITCODE
} finally {
    Pop-Location
}
exit $exitCode
