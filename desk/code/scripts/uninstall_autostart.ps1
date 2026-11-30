<#
.SYNOPSIS
  Disable the desk operator brain auto-start (V1 A2/A3 toggle - OFF).

  Unregisters the Scheduled Task created by install_autostart.ps1. Does NOT stop a
  brain that is currently running (the brain is detached + independent) - it only
  stops it from auto-starting/self-healing. To stop a running brain, kill the
  scripts.operator process tree (see RUNBOOK).

.PARAMETER TaskName
  Scheduled Task name (default: DeskOperatorBrain).

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File desk/code/scripts/uninstall_autostart.ps1
#>
param(
  [string]$TaskName = "DeskOperatorBrain",
  [string]$BackupTaskName = "DeskBackup"
)

$ErrorActionPreference = "Stop"

# Unregistering the task needs an elevated shell too. Self-elevate (UAC prompt).
$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
  Write-Host "[uninstall_autostart] Admin required - relaunching elevated (accept the UAC prompt)..." -ForegroundColor Yellow
  $fwd = @("-ExecutionPolicy", "Bypass", "-NoProfile", "-File", "`"$PSCommandPath`"",
    "-TaskName", "`"$TaskName`"", "-BackupTaskName", "`"$BackupTaskName`"")
  $child = Start-Process -FilePath "powershell.exe" -Verb RunAs -ArgumentList $fwd -Wait -PassThru
  exit $child.ExitCode
}

$marker = "Desk platform (install_autostart.ps1)"
$any = $false
foreach ($name in @($TaskName, $BackupTaskName)) {
  $task = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
  if ($null -ne $task) {
    if ($task.Description -ne $marker) {
      # Same name, not our task: leave it alone (audit M17).
      Write-Host "[uninstall_autostart] '$name' was not created by Desk - leaving it alone." -ForegroundColor Yellow
      continue
    }
    Unregister-ScheduledTask -TaskName $name -Confirm:$false
    Write-Host "[uninstall_autostart] '$name' unregistered." -ForegroundColor Green
    $any = $true
  }
  else {
    Write-Host "[uninstall_autostart] '$name' is not registered - skipping." -ForegroundColor Yellow
  }
}
if ($any) {
  Write-Host "[uninstall_autostart] Auto-start/self-heal + scheduled backups are OFF." -ForegroundColor Green
  Write-Host "[uninstall_autostart] (A running brain keeps running - kill its process tree to stop it.)" -ForegroundColor Cyan
}
