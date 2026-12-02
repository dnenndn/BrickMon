@echo off
REM Shrink BrickMon's databases (app\var\*.db) once: switches them to the new format that gives freed space back
REM to the disk. Stops the BrickMon service while it runs (a few minutes for big files), then starts it again.
REM Run as administrator (right-click - Run as administrator).
setlocal
cd /d "%~dp0app"
set "PY="
for /f "delims=" %%P in ('py -3 -c "import sys;print(sys.executable)" 2^>nul') do set "PY=%%P"
if not defined PY for /f "delims=" %%P in ('python -c "import sys;print(sys.executable)" 2^>nul') do set "PY=%%P"
if not defined PY goto nopython
echo Stopping the BrickMon service ...
net stop BrickMon >nul 2>&1
echo Compacting the databases in %CD%\var (do not close this window) ...
for %%F in (var\*.db) do "%PY%" -m core.compact "%%F"
echo Starting the BrickMon service ...
net start BrickMon >nul 2>&1
echo Done.
pause
goto :eof
:nopython
echo Python was not found.
pause
