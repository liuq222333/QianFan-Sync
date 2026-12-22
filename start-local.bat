@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
set "PATH=%CD%\dependency\bin;%CD%\backend\bin;%CD%\dependency\node;%PATH%"
set "PYTHONUTF8=1"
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
