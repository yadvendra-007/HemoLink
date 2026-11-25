@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"

echo ============================================
echo   HemoLink Production - Auto Setup ^& Start
echo ============================================

where python >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python is not installed or not in PATH.
    pause
    exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
    echo [1/5] Creating virtual environment...
    python -m venv .venv
    if errorlevel 1 (
        echo [ERROR] Failed to create virtual environment.
        pause
        exit /b 1
    )
) else (
    echo [1/5] Virtual environment already exists.
)

call ".venv\Scripts\activate.bat"

echo [2/5] Installing dependencies...
pip install -q -r requirements.txt
if errorlevel 1 (
    echo [ERROR] Failed to install dependencies.
    pause
    exit /b 1
)

if not exist ".env" (
    if exist ".env.example" (
        echo [3/5] Creating .env from .env.example...
        copy /Y ".env.example" ".env" >nul
        echo [NOTE] Remember to replace the default keys in .env before public deployment.
    ) else (
        echo [WARN] Neither .env nor .env.example found. Using default dev settings.
    )
) else (
    echo [3/5] .env file found.
)

echo [4/5] Running automated tests...
python -m unittest discover -s tests -v
if errorlevel 1 (
    echo [ERROR] Automated tests failed. Fix errors before starting.
    pause
    exit /b 1
)

echo [5/5] Starting HemoLink server at http://localhost:8000 ...
start "" http://localhost:8000
uvicorn backend.app.main:app --host 0.0.0.0 --port 8000

pause
