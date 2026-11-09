@echo off
chcp 65001 >nul
rem WorkBuddy Context & Effort Max Tool - double click to run (by Wei Lisi)
rem If WorkBuddy is still running, it will ask whether to force-quit it.
rem
rem NOTE: keep this file ASCII-only. cmd.exe mis-reads UTF-8 multibyte text
rem while the console is at codepage 65001 and can skip or garble whole
rem commands. All Chinese text is printed by the Python side instead.
cd /d "%~dp0"
title WorkBuddy Max Tool - maximize (by Wei Lisi)
echo ============================================================
echo   Maximize: config defaults + past chats + scheduled tasks
echo   If WorkBuddy is running, it will ask before force-quitting.
echo ============================================================
echo.

rem Require a Python that actually runs AND is 3.10+.
rem "where python" alone is not enough: Windows ships a Store stub named
rem python.exe that `where` finds but that just opens the Store.
set "PY="
for %%C in (py python python3) do (
    if not defined PY (
        %%C -c "import sys;raise SystemExit(0 if sys.version_info>=(3,10) else 1)" >nul 2>nul
        if not errorlevel 1 set "PY=%%C"
    )
)
if defined PY (
    %PY% workbuddy_maximize.py
    goto :done
)
echo.
echo [!] Python 3.10+ not found on this PC.
echo     - Install Python 3.10+ from https://www.python.org/downloads/
echo       (tick "Add Python to PATH"), then double-click this file again.
echo     - Or just double-click the .exe in this folder (no Python needed).
:done
echo.
pause
