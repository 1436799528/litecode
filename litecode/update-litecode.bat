@echo off
title Update + start LiteCode
cd /d "%~dp0"
echo ============================================================
echo  LiteCode UPDATE + START
echo  1) If a LiteCode server black window is already open,
echo     CLOSE it first (so files can be replaced).
echo  2) This downloads the newest build from your Google Drive
echo     LiteCode folder and applies it here. Your .env keys and
echo     saved chats are NOT touched.
echo  3) Then it starts LiteCode. Open http://127.0.0.1:8765
echo ============================================================
echo.
pause
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0update-litecode.ps1"
echo.
echo Done. Press any key to close this window.
pause >nul
