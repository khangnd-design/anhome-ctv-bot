@echo off
setlocal EnableExtensions
cd /d "%~dp0" || exit /b 1
if not exist "data\logs" mkdir "data\logs"
if not exist "data\logs" exit /b 1

set "LOG=data\logs\watchdog.log"
set "CLEANUP=%~dp0scripts\cleanup_orphan_browsers.ps1"
set "FAILS=0"
set "MAX_FAILS=8"
if defined WATCHDOG_MAX_FAILS set "MAX_FAILS=%WATCHDOG_MAX_FAILS%"
set "DELAY=5"
if defined WATCHDOG_BASE_DELAY set "DELAY=%WATCHDOG_BASE_DELAY%"

:run
call "%~dp0start.bat"
set "result=%errorlevel%"
if "%result%"=="0" exit /b 0

rem 86 = setup/config failure from start.bat: stop instead of looping forever.
if "%result%"=="86" (
    >>"%LOG%" echo [watchdog] Setup/config failed ^(exit 86^). Fix the environment, then run start_vps.bat again.
    exit /b 86
)

rem Keep watchdog.log bounded to roughly 1 MiB (one rotated copy kept).
if exist "%LOG%" for %%F in ("%LOG%") do if %%~zF GTR 1048576 move /y "%%~F" "%%~F.old" >nul 2>nul

set /a FAILS+=1
set "NOW="
for /f "usebackq delims=" %%T in (`powershell.exe -NoProfile -NonInteractive -Command "Get-Date -Format 'yyyy-MM-dd HH:mm:ss'"`) do set "NOW=%%T"
if not defined NOW set "NOW=%date% %time%"

if %FAILS% GEQ %MAX_FAILS% (
    >>"%LOG%" echo [%NOW%] Server exit code %result% ^(fails=%FAILS%/%MAX_FAILS%^). Watchdog halted; fix the cause, then run start_vps.bat again.
    exit /b 1
)

>>"%LOG%" echo [%NOW%] Server exit code %result% ^(fails=%FAILS%/%MAX_FAILS%^). Restarting in %DELAY%s.

if exist "%CLEANUP%" (
    powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "%CLEANUP%" -ProfileRoot "%~dp0data\browser_profiles" >nul 2>nul
    if errorlevel 86 (
        >>"%LOG%" echo [%NOW%] Another bot instance owns the browser profiles ^(exit 86^). Watchdog halted.
        exit /b 86
    )
)

powershell.exe -NoProfile -NonInteractive -Command "Start-Sleep -Seconds %DELAY%" || exit /b 1

if %FAILS% GEQ 6 (
    set "DELAY=300"
) else if %FAILS% GEQ 4 (
    set "DELAY=120"
) else if %FAILS% GEQ 2 (
    set "DELAY=30"
) else (
    set "DELAY=15"
)
goto run
