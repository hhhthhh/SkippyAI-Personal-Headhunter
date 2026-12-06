@echo off
title Skippy - Docker Deployment
color 0A
cd /d "%~dp0"

echo =======================================================
echo          Skippy - Windows Docker One-Click Launch
echo =======================================================
echo.

:: 1. Verify Docker is installed
where docker >nul 2>&1
IF %ERRORLEVEL% NEQ 0 (
    echo [ERROR] Docker is not installed on this system!
    echo.
    echo Please download and install Docker Desktop for Windows:
    echo https://www.docker.com/products/docker-desktop/
    echo.
    pause
    exit /b 1
)

:: 2. Verify Docker daemon is running
docker info >nul 2>&1
IF %ERRORLEVEL% NEQ 0 (
    echo [NOTICE] Docker is installed, but Docker Desktop is not running.
    echo.
    echo Please start Docker Desktop from your Start Menu.
    echo Wait until the whale icon in your taskbar says "Docker Desktop is running",
    echo then press any key below to continue.
    echo.
    pause
    docker info >nul 2>&1
    IF %ERRORLEVEL% NEQ 0 (
        echo [ERROR] Docker Desktop is still not running. Please start it and try again.
        pause
        exit /b 1
    )
)

:: 3. Detect modern 'docker compose' vs legacy 'docker-compose'
set DOCKER_COMPOSE=docker compose
docker compose version >nul 2>&1
IF %ERRORLEVEL% NEQ 0 (
    set DOCKER_COMPOSE=docker-compose
)

:: 4. Prepare persistent data directory and migrate any legacy root state files
if not exist "data" mkdir "data"
for %%F in (skippy.db .env resume.md resumes.json custom_prompt.txt custom_user_prompt.txt profile_alignment.json prompt_presets.json inbox.json app_settings.json) do (
    if exist "%%F" (
        for %%S in ("%%F") do if %%~zS GTR 0 (
            if not exist "data\%%F" copy /y "%%F" "data\%%F" >nul
        )
    )
)
if not exist "data\custom_prompt.txt" (
    if exist "custom_prompt.template.txt" copy /y "custom_prompt.template.txt" "data\custom_prompt.txt" >nul
)
if not exist "data\custom_user_prompt.txt" (
    if exist "custom_prompt.template.txt" copy /y "custom_prompt.template.txt" "data\custom_user_prompt.txt" >nul
)
if not exist "data\prompt_presets.json" (
    if exist "prompt_presets.template.json" copy /y "prompt_presets.template.json" "data\prompt_presets.json" >nul
)

echo Building and starting the Skippy container...
%DOCKER_COMPOSE% up -d --build
IF %ERRORLEVEL% NEQ 0 (
    echo.
    echo [ERROR] Failed to start Docker container.
    pause
    exit /b 1
)

echo.
echo Waiting for Skippy web interface to become ready...
powershell -command "for ($i=0; $i -lt 30; $i++) { try { $r = Invoke-WebRequest -Uri 'http://localhost:8501' -UseBasicParsing -TimeoutSec 2; if ($r.StatusCode -eq 200) { break } } catch {}; Start-Sleep -Seconds 1 }"

echo.
echo =======================================================
echo  [ RUNNING ] SKIPPY IS NOW LIVE IN DOCKER!
echo.
echo  Dashboard: http://localhost:8501
echo.
echo  To stop Skippy later, open this folder in terminal
echo  and run: %DOCKER_COMPOSE% down
echo =======================================================
echo.

:: Automatically open default web browser
start http://localhost:8501

timeout /t 5 >nul
exit