@echo off
setlocal
cd /d "%~dp0"
title PermBot updater

where git >nul 2>&1 || (echo Git is not installed. Get it from https://git-scm.com/download/win & pause & exit /b 1)

rem First run on a fresh copy: connect this folder to GitHub without touching data, music or the token.
if not exist ".git" (
    echo Connecting this folder to GitHub...
    git init -q -b main
    git remote add origin https://github.com/TriP726/PermBot.git
)

echo Checking GitHub for updates...
git fetch -q origin main || (echo Could not reach GitHub. & pause & exit /b 1)

git rev-parse -q --verify HEAD >nul 2>&1 || goto apply
for /f %%i in ('git rev-parse HEAD') do set "LOCAL=%%i"
for /f %%i in ('git rev-parse origin/main') do set "REMOTE=%%i"
if "%LOCAL%"=="%REMOTE%" (echo Already up to date. & pause & exit /b 0)

echo.
echo Changes coming from GitHub:
git --no-pager diff --stat HEAD origin/main
echo.

rem Warn if this would throw away code that exists here but not on GitHub main (e.g. an unmerged pull request).
git merge-base --is-ancestor HEAD origin/main >nul 2>&1
if errorlevel 1 (
    echo WARNING: this PC has code that is not on GitHub main. Updating will replace it with GitHub's version.
    choice /m "Continue anyway"
    if errorlevel 2 exit /b 1
)
git diff --quiet HEAD 2>nul
if errorlevel 1 (
    echo WARNING: files were edited on this PC. Updating will overwrite those edits.
    choice /m "Continue anyway"
    if errorlevel 2 exit /b 1
)

:apply
echo Stopping the bot...
powershell -NoProfile -Command "$root = (Resolve-Path '.').Path; Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | Where-Object { $_.CommandLine -match 'main\.py' -and $_.ExecutablePath -like \"$root*\" } | ForEach-Object { taskkill /T /F /PID $_.ProcessId | Out-Null }"

echo Downloading the new version...
git reset -q --hard origin/main || (echo Update failed. & pause & exit /b 1)
git branch -q --set-upstream-to=origin/main main >nul 2>&1

echo Updating Python packages...
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -m pip install -q --disable-pip-version-check -r requirements.txt
) else (
    echo No .venv found; set it up with the README steps, then run this again.
    pause & exit /b 1
)

echo Starting the bot...
start "PermBot" cmd /k start.bat
echo Done.
timeout /t 5 >nul
endlocal
