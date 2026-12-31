@echo off
title LiteCode server - leave this window open while you use LiteCode
cd /d "%~dp0"
echo Starting LiteCode...
echo Then open this address in your browser:  http://127.0.0.1:8765
echo (Keep this black window OPEN while using LiteCode. Close it or press Ctrl+C to stop.)
echo.
start /b cmd /c "timeout /t 3 /nobreak >nul && start http://127.0.0.1:8765"
where python >nul 2>nul
if %errorlevel%==0 (
  python litecode.py --web
) else (
  py litecode.py --web
)
echo.
echo LiteCode server stopped. Press any key to close this window.
pause >nul
