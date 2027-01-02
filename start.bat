@echo off
setlocal
cd /d "%~dp0" || exit /b 1
if not exist ".venv\Scripts\python.exe" (
    echo Creating Python virtual environment...
    where python >nul 2>nul || (echo Python 3.11+ was not found in PATH. & exit /b 86)
    python -m venv .venv || exit /b 86
    type nul > ".venv\setup-pending"
)
if exist ".venv\setup-pending" (
    ".venv\Scripts\python.exe" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" || (echo Python 3.11+ is required. & exit /b 86)
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt || exit /b 86
    ".venv\Scripts\python.exe" -m playwright install chromium || exit /b 86
    del ".venv\setup-pending" || exit /b 86
)
rem AppConfig reads APP_HOST and APP_PORT from the environment or .env.
".venv\Scripts\python.exe" -c "from app.config import settings; import sys, uvicorn; blocked = settings.requires_admin_password and not settings.dashboard_admin_password; print('DASHBOARD_ADMIN_PASSWORD is required in Docker or on a non-loopback host.') if blocked else None; sys.exit(86) if blocked else uvicorn.run('app.main:app', host=settings.app_host, port=settings.app_port, proxy_headers=False)"
exit /b %errorlevel%
