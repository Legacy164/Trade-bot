@echo off
rem Switches the experimental add-on ON (14 extra stock ETFs, small positions). No restart needed.
cd /d "%~dp0.."
findstr /r /b /c:"ADDON_MODE=..*" .env >nul 2>&1
if not errorlevel 1 (
  echo ADDON_MODE is set in .env, and it decides instead of this switch.
  echo Change ADDON_MODE in .env to off / on / busy, or empty it to use these scripts,
  echo then run scripts\start_bots.bat.
  pause
  exit /b 1
)
if not exist data mkdir data
type nul > data\ADDON_ON
if exist data\ADDON_BUSY del data\ADDON_BUSY
if exist data\ADDON_BUSY.txt del data\ADDON_BUSY.txt
echo.
echo Add-on switch is ON (normal mode, about 11 trades a month for the whole bot).
echo Waiting 70 seconds for the daily bot to notice...
timeout /t 70 /nobreak >nul
docker compose logs --tail 60 daily-bot 2>nul | findstr /i /c:"add-on"
if errorlevel 1 (
  echo The daily bot has not confirmed yet. If you have not run scripts\start_bots.bat since
  echo copying the new files, run it now. The switch stays ON either way.
)
echo.
echo New add-on positions are opened after the next US market close.
echo To switch it off again: scripts\addon_off.bat
pause
