@echo off
REM Shrink BrickMon's databases (app\var\*.db) once and remove flashing bits from the event log.
REM Stops BrickMon while it runs (service AND any BrickMon started by hand or by a scheduled task), then starts the
REM service again. Right-click - Run as administrator.
setlocal
net session >nul 2>&1
if errorlevel 1 goto noadmin
cd /d "%~dp0app"
set "PY="
for /f "delims=" %%P in ('py -3 -c "import sys;print(sys.executable)" 2^>nul') do set "PY=%%P"
if not defined PY for /f "delims=" %%P in ('python -c "import sys;print(sys.executable)" 2^>nul') do set "PY=%%P"
if not defined PY goto nopython

echo Stopping the BrickMon service ...
net stop BrickMon >nul 2>&1
echo Stopping any other BrickMon still running (started by hand or by a scheduled task) ...
powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*brickmon.py*' } | ForEach-Object { Write-Host ('  stopping process ' + $_.ProcessId); Stop-Process -Id $_.ProcessId -Force }"
timeout /t 5 /nobreak >nul

echo Compacting the databases in %CD%\var (do not close this window) ...
"%PY%" -c "import glob,sys; from core.compact import main; sys.exit(main(sorted(glob.glob(r'var\*.db'))))"
if errorlevel 1 echo Some files were still in use and were skipped - see the lines above.

echo Starting the BrickMon service ...
net start BrickMon >nul 2>&1
echo Done.
pause
goto :eof

:noadmin
echo Please right-click compact_db.bat and choose "Run as administrator".
pause
goto :eof

:nopython
echo Python was not found.
pause
