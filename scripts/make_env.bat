@echo off
rem Creates or updates .env with your Alpaca paper keys and Telegram token (checked, never shown).
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0make_env.ps1" %*
pause
