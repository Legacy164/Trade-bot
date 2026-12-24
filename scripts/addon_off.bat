@echo off
rem Switches the experimental add-on OFF: no new add-on positions.
rem Add-on positions that are already open are still sold by their normal exit rule.
cd /d "%~dp0.."
findstr /r /b /c:"ADDON_MODE=..*" .env >nul 2>&1
if not errorlevel 1 (
  echo ADDON_MODE is set in .env, and it decides instead of this switch.
  echo Change ADDON_MODE in .env to off / on / busy, or empty it to use these scripts,
  echo then run scripts\start_bots.bat.
  pause
  exit /b 1
)
if exist data\ADDON_ON del data\ADDON_ON
if exist data\ADDON_ON.txt del data\ADDON_ON.txt
if exist data\ADDON_BUSY del data\ADDON_BUSY
if exist data\ADDON_BUSY.txt del data\ADDON_BUSY.txt
echo.
echo Add-on switch is OFF. No new add-on positions will be opened.
echo Add-on positions that are already open are sold by their normal exit rule.
echo.
pause
