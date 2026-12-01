@echo off
rem PS Homebrew Dashboard launcher: installs what's missing, starts the server, opens the browser.
setlocal
cd /d "%~dp0"
title PS Homebrew Dashboard
set "URL=http://127.0.0.1:8777"

rem Already running? Just open it.
powershell -NoProfile -Command "if (Get-NetTCPConnection -LocalPort 8777 -State Listen -ErrorAction SilentlyContinue) { exit 0 } else { exit 1 }"
if not errorlevel 1 (
    echo The dashboard is already running. Opening %URL%
    start "" "%URL%"
    exit /b 0
)

rem Find Python (the "py" launcher first, then python on PATH).
set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY (
    where python >nul 2>nul && set "PY=python"
)
if not defined PY (
    echo Python 3.10 or newer is needed. Get it from https://www.python.org/downloads/
    echo and tick "Add python.exe to PATH" during setup.
    pause
    exit /b 1
)

rem Install the requirements the first time (or when one is missing).
%PY% -c "import flask, ps4debug, numpy" >nul 2>nul
if errorlevel 1 (
    echo Installing requirements, this only happens once...
    %PY% -m pip install -r requirements.txt
    if errorlevel 1 (
        echo.
        echo Installing the requirements failed. See the messages above.
        pause
        exit /b 1
    )
)

rem Open the browser a few seconds after the server starts.
start "" /b powershell -NoProfile -WindowStyle Hidden -Command "Start-Sleep 3; Start-Process '%URL%'"

echo Starting the dashboard at %URL%
echo It stops by itself when you close the dashboard page (or close this window).
echo.
%PY% app.py
if errorlevel 1 (
    echo.
    echo The dashboard stopped with an error, see above.
    pause
)
