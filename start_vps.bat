@echo off
setlocal
cd /d "%~dp0" || exit /b 1
if not exist "data\logs" mkdir "data\logs"
if not exist "data\logs" exit /b 1
:run
call "%~dp0start.bat"
set "result=%errorlevel%"
if "%result%"=="0" exit /b 0
>>"data\logs\watchdog.log" echo [%date% %time%] Server exit code %result%. Restarting in 5 seconds.
powershell.exe -NoProfile -NonInteractive -Command "Start-Sleep -Seconds 5" || exit /b 1
goto run
