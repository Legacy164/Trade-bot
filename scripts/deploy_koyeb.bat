@echo off
rem Deploys the bot to Koyeb with the values in .env (see docs\KOYEB.md). The .env file is never uploaded.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0deploy_koyeb.ps1" %*
pause
