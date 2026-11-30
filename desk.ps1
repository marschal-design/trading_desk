<#
.SYNOPSIS
  desk start|stop|status|logs — run the platform without keeping a terminal open.

.DESCRIPTION
  Thin wrapper around desk/code/scripts/desk_ctl.py so the command works from the
  repository root. See documentation/RUNBOOK.md ("Running in the background").

.EXAMPLE
  .\desk.ps1 start --ui
.EXAMPLE
  .\desk.ps1 status
.EXAMPLE
  .\desk.ps1 logs -f
#>
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$python = Join-Path $root "desk\code\.venv\Scripts\python.exe"
$ctl = Join-Path $root "desk\code\scripts\desk_ctl.py"

if (-not (Test-Path $python)) {
  Write-Host "venv python not found at $python - run setup.ps1 first." -ForegroundColor Red
  exit 1
}

& $python $ctl @args
exit $LASTEXITCODE
