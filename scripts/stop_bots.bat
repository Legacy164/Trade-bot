@echo off
rem Stops the bot in Docker on this PC cleanly. Open positions stay in Alpaca and are picked up again on restart.
cd /d "%~dp0.."
docker compose down
pause
