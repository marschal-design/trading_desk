<#
.SYNOPSIS
  Optional machine-maintenance helpers for a 24/7 desk machine. Nothing is enabled
  unless you ask for it.

.DESCRIPTION
  A public Desk install should never change Windows behind the user's back, so this
  script is inert by default: without switches it only prints what each option would
  do. Every option is separate, opt-in, logged, and reversible with
  uninstall_watchdog.ps1.

    -EnableMaintenanceReboot  Register a DAILY task that offers a reboot once the
                              machine has been up for -UptimeDays. The task itself
                              does not reboot: it runs desk_reboot.ps1, which checks
                              uptime, asks the platform whether anything is at stake
                              (open trades / resting orders / crisis lock), stops the
                              brain gracefully, and only then reboots - without /f.

    -EnableAutoLogon          Let Windows log the user in after a reboot, so the
                              AtLogOn brain launcher can fire. Windows stores this
                              password in the registry IN PLAINTEXT
                              (HKLM\...\Winlogon\DefaultPassword), which is why it
                              also needs -AcknowledgePlaintextPassword. Prefer a
                              dedicated non-admin local account, or use Sysinternals
                              Autologon (it stores an LSA secret instead).

  Deliberately NOT done here: changing the bootloader. If you dual-boot, run this
  yourself - it is one command and it is not Desk's business:
      bcdedit /default "{current}"

.PARAMETER UptimeDays
  Minimum uptime before desk_reboot.ps1 will reboot (default 7).

.PARAMETER CheckHour
  Hour of the day the daily check runs (default 3).

.PARAMETER TaskName
  Scheduled Task name (default: DeskMaintenanceReboot).

.EXAMPLE
  # Show what is possible, change nothing:
  powershell -ExecutionPolicy Bypass -File desk/code/scripts/install_watchdog.ps1

.EXAMPLE
  # Offer a reboot after 7 days of uptime, checked nightly at 03:00:
  powershell -ExecutionPolicy Bypass -File desk/code/scripts/install_watchdog.ps1 -EnableMaintenanceReboot
#>
param(
  [int]$UptimeDays = 7,
  [int]$CheckHour = 3,
  [string]$TaskName = "DeskMaintenanceReboot",
  [switch]$EnableMaintenanceReboot,
  [switch]$EnableAutoLogon,
  [switch]$AcknowledgePlaintextPassword
)

$ErrorActionPreference = "Stop"
$rebootScript = Join-Path $PSScriptRoot "desk_reboot.ps1"

function Info([string]$m) { Write-Host "[watchdog] $m" -ForegroundColor Cyan }
function Good([string]$m) { Write-Host "[watchdog] $m" -ForegroundColor Green }
function Warn([string]$m) { Write-Host "[watchdog] $m" -ForegroundColor Yellow }
function Fail([string]$m) { Write-Host "[watchdog] $m" -ForegroundColor Red; exit 1 }

# ---------------------------------------------------------------- inert by default
if (-not $EnableMaintenanceReboot -and -not $EnableAutoLogon) {
  Info "Nothing to do - no switches given, so nothing on this machine was changed."
  Write-Host ""
  Write-Host "  -EnableMaintenanceReboot   offer a reboot after $UptimeDays days of uptime"
  Write-Host "                             (daily check at ${CheckHour}:00; the reboot script"
  Write-Host "                             refuses when a trade, a resting order or a crisis"
  Write-Host "                             lock is in play, and stops the brain gracefully)"
  Write-Host "  -EnableAutoLogon           let Windows log in after a reboot"
  Write-Host "                             (needs -AcknowledgePlaintextPassword; the password"
  Write-Host "                             is stored in the registry in plaintext)"
  Write-Host ""
  Write-Host "  Undo: uninstall_watchdog.ps1"
  exit 0
}

if (-not (Test-Path $rebootScript)) { Fail "desk_reboot.ps1 not found next to this script" }

# ------------------------------------------------------- 1. maintenance reboot task
if ($EnableMaintenanceReboot) {
  Info "Registering '$TaskName' (daily at ${CheckHour}:00, reboots only after $UptimeDays days of uptime)..."
  $action = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument ("-ExecutionPolicy Bypass -NoProfile -WindowStyle Hidden -File `"$rebootScript`" -MinUptimeDays $UptimeDays")
  $trigger = New-ScheduledTaskTrigger -Daily -At ([datetime]::Today.AddHours($CheckHour))
  # Runs as the logged-on user, not SYSTEM: the brain runs as that user, and SYSTEM
  # cannot talk to its bus or read its DPAPI credentials.
  $principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" `
    -LogonType Interactive -RunLevel Limited
  # StartWhenAvailable is safe here BECAUSE desk_reboot.ps1 re-checks uptime and the
  # platform state; a missed nightly run cannot turn into a surprise reboot.
  $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 15) -MultipleInstances IgnoreNew
  Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
    -Principal $principal -Settings $settings -Force | Out-Null
  Good "  '$TaskName' registered. It will not reboot before the machine has been up $UptimeDays days."
  Good "  Log: desk/state/logs/reboot.log   Dry run: powershell -File `"$rebootScript`" -DryRun"
}

# ------------------------------------------------------------------- 2. auto-logon
if ($EnableAutoLogon) {
  if (-not $AcknowledgePlaintextPassword) {
    Warn "Auto-logon refused: Windows stores this password in PLAINTEXT under"
    Warn "  HKLM\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon\DefaultPassword"
    Warn "Re-run with -EnableAutoLogon -AcknowledgePlaintextPassword if you accept that."
    Warn "Consider Sysinternals Autologon (LSA secret) or a dedicated non-admin account."
    exit 1
  }
  $isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
  if (-not $isAdmin) {
    Warn "Admin required for the Winlogon registry keys - relaunching elevated (accept UAC)..."
    $fwd = @("-ExecutionPolicy", "Bypass", "-NoProfile", "-File", "`"$PSCommandPath`"",
      "-UptimeDays", $UptimeDays, "-CheckHour", $CheckHour, "-TaskName", "`"$TaskName`"",
      "-EnableAutoLogon", "-AcknowledgePlaintextPassword")
    if ($EnableMaintenanceReboot) { $fwd += "-EnableMaintenanceReboot" }
    $child = Start-Process -FilePath "powershell.exe" -Verb RunAs -ArgumentList $fwd -Wait -PassThru
    exit $child.ExitCode
  }

  Info "Configuring auto-logon..."
  $username = $env:USERNAME
  $domain = $env:USERDOMAIN
  $secure = Read-Host -Prompt "Password for '$domain\$username' (stored plaintext in HKLM Winlogon)" -AsSecureString
  $password = [Runtime.InteropServices.Marshal]::PtrToStringAuto(
    [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure))

  $winlogon = "HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon"
  Set-ItemProperty -Path $winlogon -Name AutoAdminLogon -Value "1" -Type String
  Set-ItemProperty -Path $winlogon -Name DefaultUserName -Value $username -Type String
  Set-ItemProperty -Path $winlogon -Name DefaultDomainName -Value $domain -Type String
  Set-ItemProperty -Path $winlogon -Name DefaultPassword -Value $password -Type String
  Good "  Auto-logon enabled for '$domain\$username'."
  Warn "  Reminder: the password is now readable in the registry. Undo with uninstall_watchdog.ps1."
}

Write-Host ""
Good "Done. Undo everything with: uninstall_watchdog.ps1"
