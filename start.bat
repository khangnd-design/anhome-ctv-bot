@echo off
cd /d "%~dp0"
if not exist ".venv" (
    echo Creating Python virtual environment...
    python -m venv .venv
)
call .venv\Scripts\activate.bat
echo Starting Anhome CTV Bot Dashboard at http://127.0.0.1:8000 ...
uvicorn app.main:app --host 127.0.0.1 --port 8000
pause
