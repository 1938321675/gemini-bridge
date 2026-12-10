@echo off
chcp 65001 >nul
title Gemini Bridge
powershell -NoProfile -ExecutionPolicy RemoteSigned -File "%~dp0start-bridge.ps1" %*
set "result=%ERRORLEVEL%"
if not "%result%"=="0" pause
exit /b %result%
