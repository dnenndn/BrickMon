@echo off
setlocal
net session >nul 2>&1
if not errorlevel 1 goto admin
set "BM_SELF=%~f0"
powershell -NoProfile -Command "Start-Process -FilePath $env:ComSpec -ArgumentList '/k', ('\"\"' + $env:BM_SELF + '\"\"') -Verb RunAs"
exit /b

:admin
cd /d "%~dp0"
set "NSSM="
if exist "%~dp0nssm.exe" set "NSSM=%~dp0nssm.exe"
if not defined NSSM if exist "%~dp0nssm\win64\nssm.exe" set "NSSM=%~dp0nssm\win64\nssm.exe"
if not defined NSSM for /f "delims=" %%N in ('where nssm 2^>nul') do if not defined NSSM set "NSSM=%%N"
if not defined NSSM goto sconly
"%NSSM%" stop BrickMon
"%NSSM%" remove BrickMon confirm
goto oldtask
:sconly
sc stop BrickMon
sc delete BrickMon
:oldtask
schtasks /End /TN "BRICKMON" >nul 2>&1
schtasks /Delete /TN "BRICKMON" /F >nul 2>&1
echo The BrickMon service is removed.
pause
