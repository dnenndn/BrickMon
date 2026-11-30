@echo off
cd /d "%~dp0"
REM install the Python packages on first run (or when one is missing)
python -c "import flask, waitress, snap7, truststore" 2>nul || (
  echo Installing missing Python packages ^(flask, waitress, python-snap7, truststore^)...
  python -m pip install -r requirements.txt || (
    echo.
    echo pip failed - check the internet connection, then run: python -m pip install -r requirements.txt
    pause
    exit /b 1
  )
)
cd app
python brickmon.py
pause
