@echo off
setlocal
cd /d "%~dp0"
wsl.exe -d Ubuntu -u root -- bash ./tools/ai-stack.sh stop
if errorlevel 1 pause
