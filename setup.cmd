@echo off
rem setup — first-run installer/wizard, runnable from any shell.
rem
rem Same reason as desk.cmd: a .ps1 has no file association on a stock Windows
rem install, so double-clicking or typing ".\setup.ps1" in cmd.exe opens Notepad.
rem This always goes through PowerShell with a process-scoped bypass.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0setup.ps1" %*
exit /b %ERRORLEVEL%
