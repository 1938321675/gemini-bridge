@echo off
chcp 65001 >nul
title Gemini Bridge Setup
powershell -NoProfile -ExecutionPolicy RemoteSigned -File "%~dp0setup-friend.ps1"
set "result=%ERRORLEVEL%"
pause
exit /b %result%
