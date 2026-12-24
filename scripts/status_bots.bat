@echo off
rem Shows whether the bots are running and their latest log lines. Also saved to data\docker_status.log
cd /d "%~dp0.."
if not exist data mkdir data
set ADDON=OFF
for /f "tokens=1,* delims==" %%a in ('findstr /b /c:"ADDON_MODE=" .env 2^>nul') do set MODE=%%b
if exist data\ADDON_ON set ADDON=ON
if exist data\ADDON_ON.txt set ADDON=ON
if "%ADDON%"=="ON" if exist data\ADDON_BUSY set ADDON=ON - busy mode
if not "%MODE%"=="" set ADDON=%MODE% - from ADDON_MODE in .env
(echo ==== %date% %time% & echo Experimental add-on switch: %ADDON% & docker compose ps & docker compose logs --tail 30) > data\docker_status.log 2>&1
type data\docker_status.log
pause
