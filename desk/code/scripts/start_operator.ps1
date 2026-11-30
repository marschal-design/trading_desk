<#
.SYNOPSIS
  Brain-only boot-chain launcher for the operator (V1 A1).

  The one command that brings the live trading brain up reliably — the thing the
  auto-start Scheduled Task (A2) invokes at logon. It chains, with health-gates:

    1. AutoTrading ON for each demo/live execution terminal (spawn + login + Ctrl+E,
       via scripts.enable_autotrading — idempotent + self-verifying). Non-fatal: a
       failure WARNs loudly (the brain still runs paper + observation) but is reported.
    2. The operator brain (scripts.operator) started DETACHED + PERSISTENT (reuse DBs,
       reload instances in place, restore state — survives a restart). The candle-feed
       terminal (ic_demo_1) self-launches inside the operator.
    3. Health-gate: wait for the bus port, then confirm the brain armed its instances
       ("[spawn] N/M instances spawned + armed" + "Going LIVE") in the log.

  Idempotent: if the bus port is already listening it does NOT start a second brain
  (avoids the double-bind). The brain runs INDEPENDENT of the UI — start the cockpit
  separately with run_ui.ps1 -Brain none (it attaches to this brain).

.PARAMETER DemoAccounts
  Execution terminals to enable AutoTrading on before boot (default: ic_demo_5, ic_demo_6
  — the operator.json execution accounts).

.PARAMETER SkipAutoTrading
  Skip step 1 (e.g. terminals already prepared, or a paper-only run).

.PARAMETER Clean
  Pass --clean to the operator (OPT-IN fresh run: despawn + wipe). Default is PERSISTENT.

.PARAMETER BusPort
  Bus port to health-check (default 7777).

.PARAMETER ArmTimeoutSec
  How long to wait for the brain to arm its instances after the port opens (default 120).

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File desk/code/scripts/start_operator.ps1
.EXAMPLE
  powershell -ExecutionPolicy Bypass -File desk/code/scripts/start_operator.ps1 -SkipAutoTrading
#>
param(
  [string[]]$DemoAccounts = @("ic_demo_5", "ic_demo_6"),
  [switch]$SkipAutoTrading,
  [switch]$Clean,
  [int]$BusPort = 7777,
  [int]$ArmTimeoutSec = 120
)

$ErrorActionPreference = "Stop"
$code = Split-Path -Parent $PSScriptRoot          # desk/code
$venvPy = Join-Path $code ".venv\Scripts\python.exe"
$logDir = Join-Path $code "..\state\logs"
$brainLog = Join-Path $logDir "brain_operator.log"
$brainErr = Join-Path $logDir "brain_operator.err.log"
if (-not (Test-Path $logDir)) { New-Item -ItemType Directory -Force -Path $logDir | Out-Null }

function Info($m) { Write-Host "[start_operator] $m" -ForegroundColor Cyan }
function Warn($m) { Write-Host "[start_operator] $m" -ForegroundColor Yellow }
function Fail($m) { Write-Host "[start_operator] $m" -ForegroundColor Red; exit 1 }

function Test-Port([int]$Port) {
  $null -ne (Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)
}
function Wait-Port([int]$Port, [int]$TimeoutSec) {
  $deadline = (Get-Date).AddSeconds($TimeoutSec)
  while ((Get-Date) -lt $deadline) {
    if (Test-Port $Port) { return $true }
    Start-Sleep -Milliseconds 500
  }
  return $false
}

# ---- 0. Preflight ----
if (-not (Test-Path $venvPy)) { Fail "venv python not found at $venvPy" }
Info ("mode={0} | demo={1} | bus=:{2}" -f ($(if ($Clean) { "CLEAN" } else { "PERSISTENT" })), ($DemoAccounts -join ","), $BusPort)

# ---- 1. Idempotent: a brain already owns the bus → reuse it ----
if (Test-Port $BusPort) {
  Info "Bus already listening on :$BusPort -- a brain is up. NOT starting a second one."
  exit 0
}

# ---- 2. AutoTrading on each execution terminal (non-fatal; report failures) ----
$atFailures = @()
if (-not $SkipAutoTrading) {
  foreach ($acct in $DemoAccounts) {
    Info "Enabling AutoTrading on $acct ..."
    # Native call: do NOT redirect stderr (PS 5.1 would wrap it as a terminating error).
    & $venvPy "-u" "-m" "scripts.enable_autotrading" "--account" $acct
    if ($LASTEXITCODE -ne 0) {
      $atFailures += $acct
      Warn "AutoTrading FAILED for $acct (exit $LASTEXITCODE) -- demo fills on $acct will be rejected until fixed."
    }
    else { Info "AutoTrading ON for $acct." }
  }
}
else { Info "Skipping AutoTrading (--SkipAutoTrading)." }

# ---- 3. Start the operator brain DETACHED + PERSISTENT ----
$brainArgs = @("-u", "-m", "scripts.operator")
if ($Clean) { $brainArgs += "--clean" }
Info "Starting operator brain detached -> bus :$BusPort (log: $brainLog) ..."
Start-Process -FilePath $venvPy -ArgumentList $brainArgs -WorkingDirectory $code `
  -RedirectStandardOutput $brainLog -RedirectStandardError $brainErr -WindowStyle Hidden | Out-Null

if (-not (Wait-Port $BusPort 60)) {
  Fail "Brain did not open bus :$BusPort within 60s -- see $brainErr"
}
Info "Bus up on :$BusPort."

# ---- 4. Health-gate: confirm the brain armed its instances + went live ----
$deadline = (Get-Date).AddSeconds($ArmTimeoutSec)
$armed = $false
$live = $false
while ((Get-Date) -lt $deadline) {
  if (Test-Path $brainLog) {
    $tail = Get-Content $brainLog -Tail 40 -ErrorAction SilentlyContinue
    if ($tail -match "instances spawned \+ armed") { $armed = $true }
    if ($tail -match "streaming LIVE candles") { $live = $true }
    if ($armed -and $live) { break }
  }
  Start-Sleep -Milliseconds 750
}

# ---- 5. Report ----
if ($armed -and $live) { Info "Brain ARMED + LIVE on :$BusPort." }
elseif ($armed) { Warn "Brain armed but 'LIVE' marker not seen within ${ArmTimeoutSec}s -- check $brainLog." }
else { Warn "Brain up on :$BusPort but ARMED marker not seen within ${ArmTimeoutSec}s -- check $brainLog." }

if ($atFailures.Count -gt 0) {
  Warn ("AutoTrading failed on: {0} -- demo fills there will be rejected. Re-run scripts.enable_autotrading or fix the terminal." -f ($atFailures -join ", "))
}

Info "Done. Brain runs independently; closing this window does not stop it. Cockpit: run_ui.ps1 -Brain none"
# Exit non-zero only if the brain itself never armed (Scheduled-Task restart trigger);
# an AutoTrading-only failure is a WARN, not a brain failure (paper + observation still run).
if (-not $armed) { exit 1 }
exit 0
