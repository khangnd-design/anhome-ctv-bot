@echo off
setlocal
cd /d "%~dp0" || exit /b 1
if not exist ".venv\Scripts\python.exe" (
    echo Creating Python virtual environment...
    python -m venv .venv || exit /b 1
    type nul > ".venv\setup-pending"
)
if exist ".venv\setup-pending" (
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt || exit /b 1
    ".venv\Scripts\python.exe" -m playwright install chromium || exit /b 1
    del ".venv\setup-pending"
)
rem AppConfig reads APP_HOST and APP_PORT from the environment or .env.
".venv\Scripts\python.exe" -c "from app.config import settings; import uvicorn; uvicorn.run('app.main:app', host=settings.app_host, port=settings.app_port, proxy_headers=False)"
exit /b %errorlevel%
