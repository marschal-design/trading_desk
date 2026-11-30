<#
.SYNOPSIS
  Undo install_watchdog.ps1: remove the maintenance-reboot task and turn auto-logon off.

.DESCRIPTION
  Removes every trace this toolkit may have left, and reports what was actually
  there instead of assuming. It removes the current task name AND the legacy
  'DeskWeeklyReboot' name from older installs, and it clears the Winlogon auto-logon
  values only when they are set.

  Boot order (bcdedit) is never touched: install_watchdog.ps1 no longer changes it,
  and blindly rewriting a user's bootloader is riskier than leaving it alone. If an
  older install set it, that is yours to revert:
      bcdedit /default "{current}"

.PARAMETER TaskName
  Current task name (default: DeskMaintenanceReboot). The legacy DeskWeeklyReboot is
  always removed too.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File desk/code/scripts/uninstall_watchdog.ps1
#>
param(
  [string]$TaskName = "DeskMaintenanceReboot"
)

$ErrorActionPreference = "Stop"

function Info([string]$m) { Write-Host "[uninstall_watchdog] $m" -ForegroundColor Cyan }
function Good([string]$m) { Write-Host "[uninstall_watchdog] $m" -ForegroundColor Green }
function Quiet([string]$m) { Write-Host "[uninstall_watchdog] $m" -ForegroundColor DarkGray }

$tasks = @($TaskName, "DeskWeeklyReboot") | Select-Object -Unique
$removedTask = $false
foreach ($name in $tasks) {
  $existing = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
  if ($existing) {
    Unregister-ScheduledTask -TaskName $name -Confirm:$false
    Good "Removed scheduled task '$name'."
    $removedTask = $true
  } else {
    Quiet "Scheduled task '$name' not present."
  }
}

# Auto-logon lives in HKLM: check first, elevate only if there is something to undo.
$winlogon = "HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon"
$autoLogon = (Get-ItemProperty -Path $winlogon -Name AutoAdminLogon -ErrorAction SilentlyContinue)
$hasAutoLogon = $null -ne $autoLogon -and $autoLogon.AutoAdminLogon -ne "0"

if ($hasAutoLogon) {
  $isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
  if (-not $isAdmin) {
    Info "Auto-logon is enabled and needs admin to undo - relaunching elevated..."
    $child = Start-Process -FilePath "powershell.exe" -Verb RunAs -ArgumentList @(
      "-ExecutionPolicy", "Bypass", "-NoProfile", "-File", "`"$PSCommandPath`"", "-TaskName", "`"$TaskName`"") -Wait -PassThru
    exit $child.ExitCode
  }
  Set-ItemProperty -Path $winlogon -Name AutoAdminLogon -Value "0" -Type String
  Remove-ItemProperty -Path $winlogon -Name DefaultPassword -ErrorAction SilentlyContinue
  Remove-ItemProperty -Path $winlogon -Name DefaultUserName -ErrorAction SilentlyContinue
  Remove-ItemProperty -Path $winlogon -Name DefaultDomainName -ErrorAction SilentlyContinue
  Good "Auto-logon disabled and the stored password removed."
} else {
  Quiet "Auto-logon was not enabled."
}

if (-not $removedTask -and -not $hasAutoLogon) {
  Info "Nothing was installed, so nothing changed."
}
Quiet "Boot order (bcdedit) left untouched - see the header if an older install changed it."
Good "Done."
