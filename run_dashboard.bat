@echo off
setlocal
REM Trading dashboard launcher (single entry point).
REM   run_dashboard.bat            -> menu: 1) demo  2) real  3) both
REM   run_dashboard.bat demo       -> paper account dashboard  http://127.0.0.1:8100
REM   run_dashboard.bat real       -> REAL account dashboard   http://127.0.0.1:8101
REM   run_dashboard.bat both       -> opens both in separate windows
REM Keep this file ASCII-only: cmd reads .bat files in the system code page (cp949 on Korean
REM Windows), so UTF-8 Korean text can be split into stray commands.
REM Set NO_PAUSE=1 to skip the "press any key" prompt on errors (used by the autostart task).

cd /d "%~dp0"

set "ENVNAME=%~1"
if "%ENVNAME%"=="" goto :menu
goto :dispatch

:menu
echo.
echo  KIS trading dashboard
echo  ---------------------
echo    1) demo  - paper account         http://127.0.0.1:8100
echo    2) real  - REAL money account    http://127.0.0.1:8101
echo    3) both  - open both (two windows)
echo    Q) quit
echo.
choice /C 123Q /N /M "Select [1/2/3/Q]: "
if errorlevel 4 exit /b 0
if errorlevel 3 (set "ENVNAME=both") else if errorlevel 2 (set "ENVNAME=real") else (set "ENVNAME=demo")

:dispatch
if /I "%ENVNAME%"=="both" goto :both
if /I "%ENVNAME%"=="all" goto :both
if /I "%ENVNAME%"=="demo" (
    set "ENVNAME=demo"
    set "PORT=8100"
    goto :run
)
if /I "%ENVNAME%"=="real" (
    set "ENVNAME=real"
    set "PORT=8101"
    goto :run
)
echo [ERROR] Unknown account "%ENVNAME%". Use: run_dashboard.bat [demo^|real^|both]
goto :fail

:both
REM Each dashboard runs in its own window so they can be stopped independently.
start "Dashboard - demo (8100)" "%~f0" demo
start "Dashboard - REAL (8101)" "%~f0" real
echo Started demo (http://127.0.0.1:8100) and real (http://127.0.0.1:8101) in separate windows.
endlocal
exit /b 0

:run
REM Python 3.11+ must be available (also catches the Microsoft Store "python" alias)
python -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python 3.11 or newer was not found in PATH.
    echo         Install Python and run: pip install -r requirements.txt
    goto :fail
)

REM Refuse to start a second server on the same port (e.g. the dashboard is already running)
netstat -ano | findstr /R /C:":%PORT% .*LISTENING" >nul
if not errorlevel 1 (
    echo [ERROR] Port %PORT% is already in use - the %ENVNAME% dashboard may already be running.
    echo         Open http://127.0.0.1:%PORT% or stop the running dashboard first.
    goto :fail
)

if not exist "logs\%ENVNAME%" mkdir "logs\%ENVNAME%"
set "PYTHONIOENCODING=utf-8"
set "LOGFILE=logs\%ENVNAME%\dashboard.log"
REM Console output is appended to LOGFILE forever; start a fresh file past 20 MB (one previous copy kept as .1).
REM The full logs live in logs\<env>\bot-*.jsonl and errors-*.jsonl.
for %%F in ("%LOGFILE%") do if exist "%%~fF" if %%~zF GTR 20000000 move /Y "%%~fF" "%%~fF.1" >nul
title Dashboard - %ENVNAME% (%PORT%)

echo [%DATE% %TIME%] Starting %ENVNAME% dashboard: http://127.0.0.1:%PORT%
if /I "%ENVNAME%"=="real" echo *** REAL ACCOUNT - orders are placed with real money ***
echo Output is written to %LOGFILE%. Close this window or press Ctrl+C to stop.

python -m dashboard --env %ENVNAME% >> "%LOGFILE%" 2>&1
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
    echo.
    echo [ERROR] Dashboard exited with code %RC%. Last lines of %LOGFILE%:
    powershell -NoProfile -Command "Get-Content -LiteralPath '%LOGFILE%' -Tail 20 -Encoding UTF8"
    goto :fail
)
endlocal
exit /b 0

:fail
if not defined NO_PAUSE pause
endlocal
exit /b 1
