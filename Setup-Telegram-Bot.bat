@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo Create a Python virtual environment and install requirements.txt first. See README.md.
    exit /b 1
)
".venv\Scripts\python.exe" "%~dp0bot.py" --setup
exit /b %errorlevel%
