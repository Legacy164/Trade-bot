@echo off
rem Builds and starts the daily bot in Docker (paper trading). Output is also saved to data\docker_start.log
rem The new version is built FIRST; the running bot is only replaced once the build has worked.
rem Settings and keys come from the .env file in the project folder (scripts\make_env.bat creates it).
cd /d "%~dp0.."
if not exist data mkdir data
set LOG=data\docker_start.log
echo ==== %date% %time% start_bots > "%LOG%"
if not exist .env (
  echo No .env file. Run scripts\make_env.bat first. >> "%LOG%"
  type "%LOG%" & pause & exit /b 1
)
findstr /b /c:"ALPACA_API_KEY=PK" .env >nul
if errorlevel 1 (
  echo ALPACA_API_KEY in .env is missing or not a paper key. Run scripts\make_env.bat. >> "%LOG%"
  type "%LOG%" & pause & exit /b 1
)
echo Keys found in .env, not shown. >> "%LOG%"
echo REMINDER: run the bot in one place only. If it is running on Koyeb, pause it there first. >> "%LOG%"
docker info >nul 2>&1
if errorlevel 1 (
  echo Docker Desktop is not running yet. Start Docker Desktop, wait until it says "Engine running", then run this again. >> "%LOG%"
  type "%LOG%" & pause & exit /b 1
)
type "%LOG%"
set TRIES=0
:build
set /a TRIES+=1
echo Building, attempt %TRIES% of 3. This can take a few minutes...
echo ==== build attempt %TRIES% >> "%LOG%"
docker compose build >> "%LOG%" 2>&1
if not errorlevel 1 goto built
if %TRIES% GEQ 3 goto buildfailed
echo The build failed, probably a slow download. Trying again in 30 seconds...
timeout /t 30 /nobreak >nul
goto build

:buildfailed
echo ==== BUILD FAILED >> "%LOG%"
echo.
echo ************************************************************************
echo  START FAILED: the new version could not be built, usually because a
echo  download timed out. Nothing was changed: if a bot was running, it is
echo  still running. Check your internet connection and run start_bots.bat again.
echo  Details: data\docker_start.log
echo ************************************************************************
pause
exit /b 1

:built
echo Build OK. Starting the bot...
docker stop sweep-bot >nul 2>&1
docker rm sweep-bot >nul 2>&1
docker compose up -d >> "%LOG%" 2>&1
echo ==== containers >> "%LOG%"
docker compose ps >> "%LOG%" 2>&1
echo Waiting 90 seconds for the bot to connect and load its history...
timeout /t 90 /nobreak >nul
echo ==== first log lines >> "%LOG%"
docker compose logs --tail 25 >> "%LOG%" 2>&1
echo ==== done %date% %time% >> "%LOG%"
type "%LOG%" | findstr /v /b /c:"#"
echo.
set RUNNING=
for /f %%r in ('docker inspect -f "{{.State.Running}}" daily-bot 2^>nul') do set RUNNING=%%r
if /i "%RUNNING%"=="true" goto ok
echo ************************************************************************
echo  START FAILED: the daily-bot container is not running. Look at the log
echo  lines above, or data\docker_start.log, and send them to Claude.
echo ************************************************************************
pause
exit /b 1

:ok
echo ************************************************************************
echo  OK: the daily bot is running in Docker. You can close this window;
echo  it keeps running until you run scripts\stop_bots.bat.
echo ************************************************************************
pause
