<#
.SYNOPSIS
  Install the desk operator brain as a Windows auto-start (V1 A2 + A3 in one task).

  Registers a Scheduled Task that runs the idempotent brain launcher
  (start_operator.ps1):
    - AT LOGON  -> starts the brain after a reboot/login (A2).
    - REPEAT every N minutes -> re-runs the launcher; because the launcher checks the
      bus port FIRST and exits immediately when the brain is alive, a healthy tick is a
      no-op, and a DEAD brain gets restarted (A3 auto-restart-on-crash) — no separate
      supervisor needed.

  "Run only when the user is logged on" (Interactive) is REQUIRED: enabling MT5
  AutoTrading uses UI automation (Ctrl+E), which needs a real desktop session. A
  "run whether logged on or not" task runs in session 0 (no desktop) and the
  AutoTrading step would fail.

  This is the toggle: install_autostart.ps1 to enable, uninstall_autostart.ps1 to disable.

.PARAMETER RepeatMinutes
  Health-tick interval — how often the idempotent launcher re-checks/restarts (default 5).

.PARAMETER TaskName
  Scheduled Task name (default: DeskOperatorBrain).

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File desk/code/scripts/install_autostart.ps1
#>
param(
  [int]$RepeatMinutes = 5,
  [string]$TaskName = "DeskOperatorBrain",
  [int]$BackupHour = 3,
  [int]$BackupKeep = 14,
  [string]$BackupTaskName = "DeskBackup"
)

$ErrorActionPreference = "Stop"

# Registering a RunLevel-Highest Scheduled Task needs an elevated shell. Self-elevate
# (UAC prompt) + forward the params, so the user can just run this script directly.
$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
  Write-Host "[install_autostart] Admin required - relaunching elevated (accept the UAC prompt)..." -ForegroundColor Yellow
  $fwd = @("-ExecutionPolicy", "Bypass", "-NoProfile", "-File", "`"$PSCommandPath`"",
    "-RepeatMinutes", $RepeatMinutes, "-TaskName", "`"$TaskName`"",
    "-BackupHour", $BackupHour, "-BackupKeep", $BackupKeep, "-BackupTaskName", "`"$BackupTaskName`"")
  $child = Start-Process -FilePath "powershell.exe" -Verb RunAs -ArgumentList $fwd -Wait -PassThru
  # Propagate the elevated child's exit code: a declined UAC or a failure there must
  # not look like a successful install (audit M17).
  exit $child.ExitCode
}

$launcher = Join-Path $PSScriptRoot "start_operator.ps1"
if (-not (Test-Path $launcher)) { Write-Host "launcher not found: $launcher" -ForegroundColor Red; exit 1 }

Write-Host "[install_autostart] Registering '$TaskName' -> $launcher (logon + every ${RepeatMinutes}m)" -ForegroundColor Cyan

# Never clobber a task the user (or another product) already owns: same name, no
# marker == not ours. Uninstall matches on the marker as well (audit M17).
$marker = "Desk platform (install_autostart.ps1)"
foreach ($name in @($TaskName, $BackupTaskName)) {
  $existing = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
  if ($null -ne $existing -and $existing.Description -ne $marker) {
    Write-Host "[install_autostart] A scheduled task named '$name' already exists and was not created by Desk." -ForegroundColor Red
    Write-Host "  Refusing to overwrite it. Remove it first or pass a different -TaskName/-BackupTaskName." -ForegroundColor Red
    exit 2
  }
}

$action = New-ScheduledTaskAction -Execute "powershell.exe" `
  -Argument "-ExecutionPolicy Bypass -NonInteractive -WindowStyle Hidden -File `"$launcher`""

# AtLogOn trigger + graft a repetition (the cmdlet doesn't expose repetition on AtLogOn
# directly, so we copy it from a transient Once trigger — the standard idiom).
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$rep = (New-ScheduledTaskTrigger -Once -At (Get-Date) `
    -RepetitionInterval (New-TimeSpan -Minutes $RepeatMinutes)).Repetition
$trigger.Repetition = $rep

# Interactive (has a desktop -> UI automation works), highest privileges.
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Highest

# Restart-on-failure as a backstop + don't let a hung launcher linger (it normally
# returns in ~30s once the brain is armed; the brain itself is detached and keeps running).
$settings = New-ScheduledTaskSettingsSet `
  -StartWhenAvailable `
  -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
  -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) `
  -ExecutionTimeLimit (New-TimeSpan -Minutes 10) `
  -MultipleInstances IgnoreNew

Register-ScheduledTask -TaskName $TaskName -Description $marker -Action $action -Trigger $trigger `
  -Principal $principal -Settings $settings -Force | Out-Null

# --- Daily DB + state backup task (V1 C2) ---
$code = Split-Path -Parent $PSScriptRoot              # desk/code
$venvPy = Join-Path $code ".venv\Scripts\python.exe"
Write-Host "[install_autostart] Registering '$BackupTaskName' -> backup_dbs (daily @ ${BackupHour}:00, keep $BackupKeep)" -ForegroundColor Cyan
$bAction = New-ScheduledTaskAction -Execute $venvPy `
  -Argument "-m scripts.backup_dbs --keep $BackupKeep" -WorkingDirectory $code
$bTrigger = New-ScheduledTaskTrigger -Daily -At ([datetime]::Today.AddHours($BackupHour))
$bSettings = New-ScheduledTaskSettingsSet -StartWhenAvailable `
  -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
  -ExecutionTimeLimit (New-TimeSpan -Minutes 30) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName $BackupTaskName -Description $marker -Action $bAction -Trigger $bTrigger `
  -Principal $principal -Settings $bSettings -Force | Out-Null

Write-Host "[install_autostart] Done." -ForegroundColor Green
Write-Host "[install_autostart]   '$TaskName' starts the brain at logon + self-heals every ${RepeatMinutes}m." -ForegroundColor Green
Write-Host "[install_autostart]   '$BackupTaskName' snapshots the DBs + state daily @ ${BackupHour}:00 (keep $BackupKeep)." -ForegroundColor Green
Write-Host "[install_autostart] Verify:  Get-ScheduledTask -TaskName $TaskName,$BackupTaskName" -ForegroundColor Cyan
Write-Host "[install_autostart] Disable: uninstall_autostart.ps1" -ForegroundColor Cyan
