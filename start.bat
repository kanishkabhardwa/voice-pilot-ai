@echo off
title Voice Pilot AI
cd /d "%~dp0"
where python >nul 2>nul
if errorlevel 1 (
  echo Python was not found. Install Python 3.10+ from https://python.org and tick "Add to PATH".
  pause
  exit /b 1
)
python run.py
pause
