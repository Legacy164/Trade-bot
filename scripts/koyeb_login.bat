@echo off
rem One-time: logs the Koyeb CLI in to your account. Paste your Koyeb API token when asked.
cd /d "%~dp0.."
if exist tools\koyeb.exe (tools\koyeb.exe login) else (koyeb login)
pause
