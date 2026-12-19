@echo off
rem Launches usage_report.ps1 (same folder) so it can be started with a double-click.
rem Extra arguments are passed through, e.g.:
rem   run-usage-report.bat -Site https://dxxxxxxxx.cloudfront.net -Start 2026-08-01
rem -ExecutionPolicy Bypass applies to this run only; it does not change the system setting.
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0usage_report.ps1" %*
echo.
pause
