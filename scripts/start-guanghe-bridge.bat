@echo off
chcp 65001 >nul
cd /d "%~dp0.."
if exist "backend\.venv\Scripts\python.exe" (
  "backend\.venv\Scripts\python.exe" -X utf8 scripts\guanghe_auto_bridge.py %*
) else (
  python -X utf8 scripts\guanghe_auto_bridge.py %*
)
pause
