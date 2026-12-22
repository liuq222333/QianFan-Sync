@echo off
chcp 65001 >nul
rem Publisher PC launcher: same as start-local.bat, but allows backend to listen on 0.0.0.0:5409
rem so the editing PC can call it over Tailscale. The default start-local.bat still binds 127.0.0.1.
setlocal
cd /d "%~dp0.."
set "PATH=%CD%\dependency\bin;%CD%\backend\bin;%CD%\dependency\node;%PATH%"
set "PYTHONUTF8=1"
set "SAU_LOCAL_ONLY=0"
if not exist "backend\.venv\Scripts\python.exe" (
    echo 未找到 backend\.venv，请先安装项目的 Python 依赖。
    pause
    exit /b 1
)
"backend\.venv\Scripts\python.exe" -u scripts\start_local.py %*
if errorlevel 1 (
    pause
    exit /b 1
)
