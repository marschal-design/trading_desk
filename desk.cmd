@echo off
rem desk — start/stop/status/logs from any shell.
rem
rem A .ps1 has no file association on a stock Windows install, so typing
rem ".\desk.ps1 ..." in cmd.exe, Git Bash or the Run box opens Notepad instead of
rem running it. This wrapper always goes through PowerShell with a process-scoped
rem bypass, so the machine's execution policy stays untouched.
rem
rem   desk start --ui
rem   desk status
rem   desk logs -f
rem   desk stop
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0desk.ps1" %*
exit /b %ERRORLEVEL%
