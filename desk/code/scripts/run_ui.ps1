<#
.SYNOPSIS
  Reliable one-command launcher for the desk-platform UI cockpit.

  Brings up -- idempotently, with health-gates -- the three pieces the UI needs:
    1. a BRAIN (hosts the bus the UI observes) -- started DETACHED + independent;
       closing the UI never touches it (it owns trading).
    2. the renderer -- built bundle (run-mode, reliable) or vite dev-server (dev-mode).
    3. Electron (foreground) -- the cockpit window.

  Idempotent: if the bus port is already listening it does NOT start a second brain
  (avoids the double-bind that took the soak down on 2026-06-04); if vite's :5173 is
  already up in dev-mode it reuses it.

.PARAMETER Mode
  run  (default) -- vite build -> Electron loadFile(dist). No vite process to babysit;
                   survives restarts. Use for operating + the visual review.
  dev            -- vite hot-reload server + Electron loads localhost:5173. Use while
                   actively editing the UI.

.PARAMETER Brain
  desk_run (default) -- paper-pilot brain on bus :7777 (has the full Phase 10 cockpit
                       wiring: AccountStateWriter + analytics caps + PropDemoManager).
  soak               -- acceptance_run --live on bus :7799 (REAL demo data; PREREQ: the
                       3 IC MT5 terminals up + logged in + AutoTrading ON --
                       run scripts.enable_autotrading first).
  none               -- do not start a brain; attach to whatever is on -BusUrl.

.EXAMPLE
  pwsh desk/code/scripts/run_ui.ps1
.EXAMPLE
  pwsh desk/code/scripts/run_ui.ps1 -Mode dev -Brain desk_run
.EXAMPLE
  pwsh desk/code/scripts/run_ui.ps1 -Brain soak     # observe the live soak on :7799
#>
param(
  [ValidateSet("run", "dev")] [string]$Mode = "run",
  [ValidateSet("desk_run", "soak", "operator", "none")] [string]$Brain = "desk_run",
  [string]$BusUrl = ""
)

$ErrorActionPreference = "Stop"
$code = Split-Path -Parent $PSScriptRoot          # desk/code
$ui = Join-Path $code "ui"
$venvPy = Join-Path $code ".venv\Scripts\python.exe"
$logDir = Join-Path $code "..\state\logs"
if (-not (Test-Path $logDir)) { New-Item -ItemType Directory -Force -Path $logDir | Out-Null }

function Info($m) { Write-Host "[run_ui] $m" -ForegroundColor Cyan }
function Warn($m) { Write-Host "[run_ui] $m" -ForegroundColor Yellow }
function Fail($m) { Write-Host "[run_ui] $m" -ForegroundColor Red; exit 1 }

function Test-Port([int]$Port) {
  $null -ne (Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)
}
function Wait-Port([int]$Port, [int]$TimeoutSec = 40) {
  $deadline = (Get-Date).AddSeconds($TimeoutSec)
  while ((Get-Date) -lt $deadline) {
    if (Test-Port $Port) { return $true }
    Start-Sleep -Milliseconds 500
  }
  return $false
}

# Brain -> bus port + launch command.
switch ($Brain) {
  "desk_run" { $busPort = 7777; $brainArgs = @("-u", "-m", "scripts.desk_run") }
  "soak" { $busPort = 7799; $brainArgs = @("-u", "-m", "scripts.acceptance_run", "--live", "--instruments", "BTCUSD,ETHUSD") }
  "operator" { $busPort = 7777; $brainArgs = @("-u", "-m", "scripts.operator") }
  "none" { $busPort = 0; $brainArgs = $null }
}
if (-not $BusUrl) {
  $BusUrl = if ($busPort -ne 0) { "ws://127.0.0.1:$busPort" } else { "ws://127.0.0.1:7777" }
}

Info "Mode=$Mode  Brain=$Brain  BusUrl=$BusUrl"

# ---- 1. Preflight ----
if (-not (Get-Command node -ErrorAction SilentlyContinue)) {
  # setup.ps1 vendors Node for exactly this case: use it instead of failing.
  $vendored = Get-ChildItem (Join-Path $code "..\vendors\node") -Directory -ErrorAction SilentlyContinue |
    Where-Object { Test-Path (Join-Path $_.FullName "node.exe") } |
    Sort-Object Name -Descending | Select-Object -First 1
  if ($vendored) {
    $env:PATH = "$($vendored.FullName);$env:PATH"
    Info "Node.js not on PATH -- using the vendored one: $($vendored.FullName)"
  }
  else {
    Fail "Node.js not found on PATH and not vendored under desk/vendors/node. Install Node >= 20 and retry."
  }
}
if (-not (Test-Path $venvPy)) { Fail "venv python not found at $venvPy" }
if (-not (Test-Path (Join-Path $ui "node_modules"))) {
  Info "node_modules missing -> npm ci (reproducible install) ..."
  Push-Location $ui; npm ci; Pop-Location
}

# ---- 2. Ensure brain (detached, independent, idempotent) ----
if ($Brain -ne "none") {
  if (Test-Port $busPort) {
    Info "Bus already listening on :$busPort -- reusing it (NOT starting a 2nd brain)."
  }
  else {
    if ($Brain -eq "soak" -or $Brain -eq "operator") {
      Warn "$Brain PREREQ: the demo IC MT5 terminals must be up + logged in + AutoTrading ON."
    }
    Info "Starting brain '$Brain' detached -> bus :$busPort ..."
    $brainLog = Join-Path $logDir "brain_$Brain.log"
    Start-Process -FilePath $venvPy -ArgumentList $brainArgs -WorkingDirectory $code `
      -RedirectStandardOutput $brainLog -RedirectStandardError (Join-Path $logDir "brain_$Brain.err.log") `
      -WindowStyle Hidden | Out-Null
    if (-not (Wait-Port $busPort 60)) {
      Fail "Brain did not open bus :$busPort within 60s -- see $brainLog"
    }
    Info "Brain up on :$busPort."
  }
}

# ---- 3. Renderer per mode ----
if ($Mode -eq "dev") {
  if (Test-Port 5173) {
    Info "Vite dev-server already on :5173 -- reusing it."
  }
  else {
    Info "Starting vite dev-server (:5173) detached ..."
    # Use npm.cmd explicitly: Start-Process "npm" resolves to npm.ps1 and (without a
    # redirect) ShellExecute would open it in Notepad instead of running it.
    Start-Process -FilePath "npm.cmd" -ArgumentList @("run", "dev") -WorkingDirectory $ui `
      -RedirectStandardOutput (Join-Path $logDir "vite.log") `
      -RedirectStandardError (Join-Path $logDir "vite.err.log") -WindowStyle Hidden | Out-Null
    if (-not (Wait-Port 5173 40)) { Fail "Vite did not come up on :5173 within 40s." }
  }
}
else {
  Info "Building renderer bundle (vite build) ..."
  Push-Location $ui; npm run build:bundle; if ($LASTEXITCODE -ne 0) { Pop-Location; Fail "bundle build failed" }; Pop-Location
}

# ---- 4. Electron (its OWN new window; detached so the launcher returns and the
#         cockpit runs independently -- closing it leaves the brain running) ----
$env:DESK_BUS_URL = $BusUrl
if ($Mode -eq "run") { $env:DESK_UI_MODE = "run" }
$npmScript = if ($Mode -eq "dev") { "dev:electron" } else { "run:electron" }
Info "Launching Electron (cockpit) in a NEW window. Env (DESK_BUS_URL/DESK_UI_MODE) is inherited."
# Run npm via cmd.exe in a new console window: Start-Process "npm" would resolve to
# npm.ps1 and Windows opens .ps1 in Notepad (its default handler) instead of executing.
# `cmd /k` keeps the window open so electron's logs/errors stay visible.
Start-Process -FilePath "cmd.exe" -ArgumentList @("/k", "npm run $npmScript") -WorkingDirectory $ui | Out-Null
Info "Cockpit launching in its own window on $BusUrl. Brain (if started) runs independently."
