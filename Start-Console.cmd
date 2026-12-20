@echo off
setlocal
cd /d "%~dp0" || exit /b 1
if exist "%~dp0PrivateTranslator.exe" (
    start "" "%~dp0PrivateTranslator.exe"
    exit /b 0
)
if not exist ".venv\Scripts\python.exe" (
    echo Missing .venv\Scripts\python.exe. Please check the project environment.
    pause
    exit /b 1
)
".venv\Scripts\python.exe" -m ui.launch
if errorlevel 1 (
    echo PrivateTranslator exited with an error. See details above.
    pause
    exit /b 1
)
