@echo off
cd /d "%~dp0"
title CS2 Steam Market Scanner

set PY_CMD=
python --version >nul 2>&1
if not errorlevel 1 set PY_CMD=python

if not defined PY_CMD goto try_py
goto check_venv

:try_py
py --version >nul 2>&1
if not errorlevel 1 set PY_CMD=py

:check_venv
if not defined PY_CMD goto no_python

if exist ".venv\Scripts\python.exe" goto run_app

echo Creating virtual environment...
%PY_CMD% -m venv .venv
if errorlevel 1 goto install_error

echo Installing required packages...
.venv\Scripts\python.exe -m pip install --upgrade pip >nul 2>&1
.venv\Scripts\python.exe -m pip install -r requirements.txt
if errorlevel 1 goto install_error

:run_app
echo Starting CS2 Steam Market Scanner...
echo Dashboard URL: http://127.0.0.1:8000
start "" "http://127.0.0.1:8000"
.venv\Scripts\python.exe -m uvicorn app:app --host 127.0.0.1 --port 8000
if errorlevel 1 goto app_error
goto end

:no_python
echo ERROR: Python was not found on this PC.
echo Please install Python 3.10+ from https://www.python.org/downloads/
echo Make sure to check "Add Python to PATH" during installation.
pause
goto end

:install_error
echo ERROR: Failed to install dependencies. Check your internet connection.
pause
goto end

:app_error
echo ERROR: The scanner stopped with an error.
pause

:end
