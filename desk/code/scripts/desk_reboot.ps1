<#
.SYNOPSIS
  Scheduled maintenance reboot for a 24/7 desk machine - refuses when it would cost
  something.

.DESCRIPTION
  This is the ONLY script that reboots the machine. It is deliberately conservative:

    1. uptime check   - do nothing unless the machine has been up for MinUptimeDays.
                        (A calendar trigger alone reboots a box that booted an hour
                        ago; this makes "weekly" mean "after a week of uptime".)
    2. preflight      - ask the platform whether anything is at stake: open trades,
                        resting limit/stop orders (they live at the broker and can
                        fill while the machine is off), or an active crisis lock.
    3. graceful stop  - `desk_ctl stop` sends `system.shutdown` so the brain stops its
                        winglets in order and closes its databases.
    4. shutdown /r /t 60  - with a one-minute warning and WITHOUT /f, so other
                        applications get the normal Windows shutdown path.

  Every decision is appended to state/logs/reboot.log, including the refusals: a
  maintenance task that silently does nothing is indistinguishable from a broken one.

.PARAMETER MinUptimeDays
  Only reboot when the machine has been up at least this many days (default 7).

.PARAMETER GracefulTimeoutSec
  How long the brain gets to shut down cleanly before Windows takes over (default 25).

.PARAMETER Force
  Ignore the preflight verdict. The brain is still stopped gracefully first. Use
  only when you accept losing open positions/resting orders.

.PARAMETER DryRun
  Do everything except stopping the brain and rebooting; log what would happen.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File desk/code/scripts/desk_reboot.ps1 -DryRun
#>
param(
  [int]$MinUptimeDays = 7,
  [int]$GracefulTimeoutSec = 25,
  [switch]$Force,
  [switch]$DryRun
)

$ErrorActionPreference = "Stop"
$code = Split-Path -Parent $PSScriptRoot
$root = Split-Path -Parent (Split-Path -Parent $code)
$python = Join-Path $code ".venv\Scripts\python.exe"
$ctl = Join-Path $code "scripts\desk_ctl.py"
$logDir = Join-Path $root "desk\state\logs"
if (-not (Test-Path $logDir)) { New-Item -ItemType Directory -Force -Path $logDir | Out-Null }
$logFile = Join-Path $logDir "reboot.log"

function Log([string]$message) {
  $line = "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')  $message"
  Add-Content -Path $logFile -Value $line
  Write-Host $line
}

Log "---- maintenance reboot check (MinUptimeDays=$MinUptimeDays, DryRun=$DryRun) ----"

if (-not (Test-Path $python)) {
  Log "ABORT: venv python not found at $python"
  exit 1
}

# ---- 1. uptime guard ----
try {
  $boot = (Get-CimInstance Win32_OperatingSystem -ErrorAction Stop).LastBootUpTime
  $uptimeDays = ((Get-Date) - $boot).TotalDays
} catch {
  Log "ABORT: cannot read the boot time ($($_.Exception.Message))"
  exit 1
}
Log ("uptime: {0:N2} days" -f $uptimeDays)
if ($uptimeDays -lt $MinUptimeDays) {
  Log "SKIP: uptime is below $MinUptimeDays days - not due yet"
  exit 0
}

# ---- 2. preflight (open trades / resting orders / crisis) ----
$preflightJson = & $python $ctl preflight-reboot --json 2>&1
$preflightCode = $LASTEXITCODE
Log "preflight exit=$preflightCode"
foreach ($line in $preflightJson) { Log ("preflight | " + $line) }

if ($preflightCode -ne 0) {
  if (-not $Force) {
    Log "SKIP: the platform is not safe to reboot (see the reasons above). Use -Force to override."
    exit 0
  }
  Log "OVERRIDE: -Force given, continuing despite the preflight verdict"
}

if ($DryRun) {
  Log "DRYRUN: would stop the brain and run: shutdown /r /t 60 /c 'Desk maintenance reboot'"
  exit 0
}

# ---- 3. graceful stop (system.shutdown; terminate only if it hangs) ----
$stopOutput = & $python $ctl stop --timeout $GracefulTimeoutSec 2>&1
$stopCode = $LASTEXITCODE
foreach ($line in $stopOutput) { Log ("stop | " + $line) }
if ($stopCode -ne 0) {
  Log "WARN: the brain did not report a clean stop; continuing with the OS shutdown"
}

# ---- 4. reboot without /f ----
Log "REBOOT: shutdown /r /t 60"
& shutdown.exe /r /t 60 /c "Desk maintenance reboot"
if ($LASTEXITCODE -ne 0) {
  Log "ABORT: shutdown.exe failed with exit $LASTEXITCODE"
  exit 1
}
Log "reboot scheduled"
exit 0
