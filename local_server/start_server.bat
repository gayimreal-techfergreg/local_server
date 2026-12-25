@echo off
chcp 65001 >nul
title HL2 SoundCloud Studio Server (v4)
cd /d "%~dp0"
python -m pip show yt-dlp >nul 2>&1
if errorlevel 1 python -m pip install -U yt-dlp
python server.py
pause
