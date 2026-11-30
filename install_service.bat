@echo off
setlocal
title BrickMon - install as a Windows service (NSSM)

REM No ( ) blocks anywhere in this file: a folder name such as "brickmon (1)" would break them.
REM ---------------------------------------------------------------- 1. administrator rights
net session >nul 2>&1
if not errorlevel 1 goto admin
echo Asking Windows for administrator rights...
set "BM_SELF=%~f0"
powershell -NoProfile -Command "Start-Process -FilePath $env:ComSpec -ArgumentList '/k', ('\"\"' + $env:BM_SELF + '\"\"') -Verb RunAs"
if errorlevel 1 goto noelevation
exit /b

:admin
cd /d "%~dp0"
set "SVC=BrickMon"
set "APPDIR=%~dp0app"
set "LOG=%~dp0app\var\service.log"
echo Folder: %CD%

REM ---------------------------------------------------------------- 2. find NSSM
set "NSSM="
if exist "%~dp0nssm.exe" set "NSSM=%~dp0nssm.exe"
if not defined NSSM if exist "%~dp0nssm\win64\nssm.exe" set "NSSM=%~dp0nssm\win64\nssm.exe"
if not defined NSSM for /f "delims=" %%N in ('where nssm 2^>nul') do if not defined NSSM set "NSSM=%%N"
if not defined NSSM goto nonssm
echo NSSM found: %NSSM%

REM ---------------------------------------------------------------- 3. find Python
set "PY="
for /f "delims=" %%P in ('py -3 -c "import sys;print(sys.executable)" 2^>nul') do set "PY=%%P"
if not defined PY for /f "delims=" %%P in ('python -c "import sys;print(sys.executable)" 2^>nul') do set "PY=%%P"
if not defined PY goto nopython
echo "%PY%" | find /i "WindowsApps" >nul
if not errorlevel 1 goto storepython
echo Python found: %PY%

REM ---------------------------------------------------------------- 4. Python packages, installed where the service sees them
REM -s = ignore the per-user package folder: the service runs as Local System, not as you
"%PY%" -s -c "import flask, waitress, snap7, truststore" 2>nul
if not errorlevel 1 goto packagesok
echo Installing the Python packages flask, waitress, python-snap7, truststore for all users ...
"%PY%" -m pip install -r requirements.txt
"%PY%" -s -c "import flask, waitress, snap7, truststore" 2>nul
if errorlevel 1 goto nopip
:packagesok
if not exist "%~dp0app\var" mkdir "%~dp0app\var"

REM ---------------------------------------------------------------- 5. remove the old scheduled task and an old service
schtasks /End /TN "BRICKMON" >nul 2>&1
schtasks /Delete /TN "BRICKMON" /F >nul 2>&1
if exist "%~dp0run_service.bat" del "%~dp0run_service.bat"
"%NSSM%" stop %SVC% >nul 2>&1
"%NSSM%" remove %SVC% confirm >nul 2>&1

REM ---------------------------------------------------------------- 6. create the service
"%NSSM%" install %SVC% "%PY%" brickmon.py
if errorlevel 1 goto svcfailed
"%NSSM%" set %SVC% AppDirectory "%APPDIR%" >nul
"%NSSM%" set %SVC% DisplayName "BrickMon - brick plant PLC monitor" >nul
"%NSSM%" set %SVC% Description "Monitors the SABO, B2 and B3 PLCs: alarms, production, pillars, maintenance, reports. Web page on port 8080." >nul
"%NSSM%" set %SVC% Start SERVICE_DELAYED_AUTO_START >nul
"%NSSM%" set %SVC% AppEnvironmentExtra PYTHONUNBUFFERED=1 >nul
"%NSSM%" set %SVC% AppStdout "%LOG%" >nul
"%NSSM%" set %SVC% AppStderr "%LOG%" >nul
"%NSSM%" set %SVC% AppStdoutCreationDisposition 4 >nul
"%NSSM%" set %SVC% AppStderrCreationDisposition 4 >nul
"%NSSM%" set %SVC% AppRotateFiles 1 >nul
"%NSSM%" set %SVC% AppRotateOnline 1 >nul
"%NSSM%" set %SVC% AppRotateBytes 10485760 >nul
"%NSSM%" set %SVC% AppExit Default Restart >nul
"%NSSM%" set %SVC% AppRestartDelay 10000 >nul
"%NSSM%" set %SVC% AppStopMethodSkip 6 >nul
"%NSSM%" set %SVC% AppStopMethodConsole 10000 >nul

REM ---------------------------------------------------------------- 7. start it now and check
echo.
echo Starting the service...
"%NSSM%" start %SVC%
echo Waiting 25 seconds for the web page...
timeout /t 25 /nobreak >nul
powershell -NoProfile -Command "try { $r = Invoke-WebRequest http://localhost:8080 -UseBasicParsing -TimeoutSec 5; exit 0 } catch { exit 1 }"
if errorlevel 1 goto noanswer
echo.
echo ===============================================================
echo  OK - BrickMon runs as the Windows service "%SVC%":  http://localhost:8080
echo  It starts with Windows and restarts by itself if it stops.
echo  Services list: Win+R, services.msc  -  "BrickMon - brick plant PLC monitor"
echo  Log file: %LOG%
echo  To remove the service: uninstall_service.bat
echo ===============================================================
pause
exit /b 0

:noanswer
echo.
echo BrickMon did not answer on http://localhost:8080 yet. Service state:
"%NSSM%" status %SVC%
echo Last lines of the log:
echo ---------------------------------------------------------------
set "BM_LOG=%LOG%"
powershell -NoProfile -Command "if (Test-Path -LiteralPath $env:BM_LOG) { Get-Content -LiteralPath $env:BM_LOG -Tail 25 } else { 'no log file - the service did not start' }"
echo ---------------------------------------------------------------
echo Send these lines to get help.
pause
exit /b 1

:noelevation
echo.
echo Windows did not give administrator rights. Right-click install_service.bat and choose
echo "Run as administrator" / "Executer en tant qu'administrateur".
pause
exit /b 1

:nonssm
echo.
echo nssm.exe was not found. Copy the 64-bit nssm.exe (folder win64 of the NSSM download)
echo into this folder, next to install_service.bat:
echo    %~dp0
echo then run this file again.
pause
exit /b 1

:nopython
echo.
echo Python was not found. Install Python 3.11 or newer from https://www.python.org/downloads/
echo and tick "Add python.exe to PATH" during the installation. Then run this file again.
pause
exit /b 1

:storepython
echo.
echo Only the Microsoft Store shortcut for Python was found: %PY%
echo Install Python from https://www.python.org/downloads/ - tick "Add python.exe to PATH" - then run this file again.
pause
exit /b 1

:nopip
echo.
echo The packages flask, waitress and python-snap7 could not be installed for all users.
echo Check the internet connection, then run this file again.
pause
exit /b 1

:svcfailed
echo.
echo NSSM could not create the service - see the message above.
pause
exit /b 1
